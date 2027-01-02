// Loaded into Playwright's Node driver (NODE_OPTIONS=--require). Playwright starts the browser with `detached: true`,
// which puts it in a session and process group of its own, so a SIGKILL of the runner's process group cannot reach it.
// Start browsers in the driver's own group instead: whatever kills the runner's group kills the browser with it.
const cp = require('child_process');
const spawn = cp.spawn;
cp.spawn = function (command, args, options) {
  if (options && options.detached && /chrom|headless_shell|playwright/i.test(String(command))) {
    options = Object.assign({}, options, { detached: false });
  }
  return spawn.call(this, command, args, options);
};
