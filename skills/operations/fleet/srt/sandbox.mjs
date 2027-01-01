// Runs one command inside the sandbox runtime, with extra denials on macOS: other processes' arguments and
// environment, the process table, the Keychain services, and ways for two realms to pass notes.
// Not covered: System V shared memory and message queues. macOS offers no rule that blocks them, so two
// workers that are both already hostile, one in each realm, can pass notes that way.
import { spawn } from "node:child_process";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";

const [modules, profile, ...argv] = process.argv.slice(2);
const load = createRequire(pathToFileURL(`${modules}/package.json`));
const { SandboxManager } = await import(pathToFileURL(load.resolve("@anthropic-ai/sandbox-runtime")));

const ANCHOR = "(allow process-info* (target same-sandbox))";
const DENY = [
  "(deny process-info*)",
  '(deny sysctl-read (sysctl-name-prefix "kern.procargs"))',
].join("");
// The last matching rule wins, so each denial takes the place of the stock line that would undo it.
// The Keychain line comes after the other service names, so it is where every service is denied.
const SWAPS = [
  [ANCHOR, DENY + ANCHOR],
  [
    '(allow mach-lookup (global-name "com.apple.SecurityServer"))',
    '(deny mach-lookup (global-name "com.apple.SecurityServer") (global-name "com.apple.securityd.xpc")' +
      ' (global-name "com.apple.system.notification_center")' +
      ' (global-name "com.apple.distributed_notifications@Uv3"))',
  ],
  ["(allow ipc-posix-shm)", "(deny ipc-posix-shm)"],
];

function stop(message) {
  console.error(`fleet sandbox: ${message}`);
  process.exit(78);
}

if (process.platform !== "darwin") stop("macOS only");
if (!argv.length) stop("no command");
const config = JSON.parse(readFileSync(profile, "utf8"));
if (!config.filesystem?.denyRead?.length) stop("profile denies no reads");

await SandboxManager.initialize(config);
const quote = (s) => `'${s.replaceAll("'", `'\\''`)}'`;
// The last act inside the sandbox is to kill all that is left in it, and that includes this shell. The exit code
// goes out first on a pipe the command never holds. No code on the pipe means the run failed.
// `kill -1` reaches everything this user may signal, so it must never run where the sandbox does not hold it in. The
// proof is that signalling this program, which is outside, is refused. If this program is gone there is no proof, so
// nothing is killed and the run fails. A cancelled job goes the same way.
const LAST_ACT = [
  `held() { case $(LC_ALL=C kill -0 ${process.pid} 2>&1) in *"not permitted"*) return 0 ;; esac; return 1; }`,
  "end() { held && kill -9 -1; exit 1; }",
  "trap end TERM INT HUP",
  '"$@" 3>&- <&0 &',
  "wait $!; code=$?",
  "held && echo $code >&3",
  "end",
].join("\n");
const wrapped = await SandboxManager.wrapWithSandbox(
  ["/bin/bash", "-c", LAST_ACT, "fleet", ...argv].map(quote).join(" "),
);
// If a new runtime version changes its profile, refuse to run rather than run without the denials.
// One signal rule, and it covers this sandbox only. See LAST_ACT.
if (wrapped.split("(allow signal").length !== 2 || !wrapped.includes("(allow signal (target same-sandbox))")) {
  stop("sandbox profile changed; signals may reach outside");
}
const hardened = SWAPS.reduce((text, [stock, ours]) => {
  if (text.split(stock).length !== 2) stop("sandbox profile changed; extra denials cannot be added");
  return text.replace(stock, ours);
}, wrapped);

const child = spawn("/bin/bash", ["-c", hardened], {
  stdio: ["inherit", "inherit", "inherit", "pipe"],
  detached: true,
});
let code = "";
child.stdio[3].on("data", (part) => (code += part));
for (const signal of ["SIGINT", "SIGTERM", "SIGHUP"]) {
  process.on(signal, () => {
    try {
      process.kill(-child.pid, signal);
    } catch {
      // already gone
    }
  });
}
child.on("close", async () => {
  await SandboxManager.reset();
  process.exit(/^\d+\n$/.test(code) ? Number(code) : 1);
});
