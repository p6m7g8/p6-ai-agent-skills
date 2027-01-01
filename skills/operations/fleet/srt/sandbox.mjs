// Runs one command inside the sandbox runtime, with three extra denials on macOS:
// other processes' arguments and environment, the process table, and the Keychain service.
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
// The stock profile allows the Keychain services late on, and the last matching rule wins, so these go at the end.
const LAST = '(deny mach-lookup (global-name "com.apple.SecurityServer") (global-name "com.apple.securityd.xpc"))';
const KEYCHAIN = '(allow mach-lookup (global-name "com.apple.SecurityServer"))';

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
const wrapped = await SandboxManager.wrapWithSandbox(argv.map(quote).join(" "));
// If a new runtime version changes its profile, refuse to run rather than run without the denials.
for (const line of [ANCHOR, KEYCHAIN]) {
  if (wrapped.split(line).length !== 2) stop("sandbox profile changed; extra denials cannot be added");
}
const hardened = wrapped.replace(ANCHOR, DENY + ANCHOR).replace(KEYCHAIN, LAST);

const child = spawn("/bin/bash", ["-c", hardened], { stdio: "inherit", detached: true });
for (const signal of ["SIGINT", "SIGTERM", "SIGHUP"]) {
  process.on(signal, () => {
    try {
      process.kill(-child.pid, signal);
    } catch {
      // already gone
    }
  });
}
child.on("exit", async (code) => {
  await SandboxManager.reset();
  process.exit(code ?? 1);
});
