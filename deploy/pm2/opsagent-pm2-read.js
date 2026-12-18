// opsagent-pm2-read: the only thing the ops agent's key may run on a pm2 host. It reads; it never starts, stops,
// restarts or saves anything.
//
// Installed on the pm2 host (Windows or Linux) and pinned to the agent's key in authorized_keys with
// command="node /path/to/opsagent-pm2-read.js" (docs/pm2-hosts.md), so whatever the agent asks for arrives in
// SSH_ORIGINAL_COMMAND and only these three requests are answered:
//
//   list               every pm2 app: status, restarts, exit code, start time, git origin, error-log activity, and the
//                      result of a scheduled task named <app>-healthcheck if there is one; plus the apps pm2 has saved
//                      (pm2 save) so an app that vanished still shows up
//   host               the machine: when it last booted, and how this account's start-up scheduled tasks (at boot or
//                      sign-in, in a task folder of their own) last ran
//   logs NAME LINES    the last LINES (1-200) lines of that app's error log, or of its output log if that's empty
//
// Environment variables are never sent: pm2 keeps every app's environment in its process list, with whatever secrets
// are in it, so only named fields are copied out. If the pm2 daemon isn't running this says so instead of calling pm2,
// because any pm2 command would start a new, empty daemon.

'use strict';
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync } = require('child_process');

const WIN = process.platform === 'win32';
const PM2_HOME = process.env.PM2_HOME || path.join(os.homedir(), '.pm2');
const NAME = /^[\w.@-]{1,64}$/;
const TAIL_BYTES = 256 * 1024;

function out(obj, code = 0) {
  process.stdout.write(JSON.stringify(obj) + '\n');
  process.exit(code);
}

function fail(message) {
  out({ error: message }, 2);
}

function daemonRunning() {
  try {
    const pid = parseInt(fs.readFileSync(path.join(PM2_HOME, 'pm2.pid'), 'utf8').trim(), 10);
    if (!pid) return false;
    process.kill(pid, 0); // signal 0: only asks whether the process exists
    return true;
  } catch (e) {
    return e.code === 'EPERM'; // exists, but not ours to signal
  }
}

function jlist() {
  const raw = WIN
    ? execFileSync(process.env.ComSpec || 'cmd.exe', ['/d', '/s', '/c', 'pm2.cmd jlist'], { encoding: 'utf8', maxBuffer: 64 << 20, timeout: 20000, windowsHide: true })
    : execFileSync('pm2', ['jlist'], { encoding: 'utf8', maxBuffer: 64 << 20, timeout: 20000 });
  const start = raw.indexOf('['); // pm2 can print a banner or warnings before the JSON
  return JSON.parse(start >= 0 ? raw.slice(start) : raw);
}

function saved() {
  try {
    return JSON.parse(fs.readFileSync(path.join(PM2_HOME, 'dump.pm2'), 'utf8')).map((p) => p.name).filter(Boolean);
  } catch {
    return null; // never saved
  }
}

function fileInfo(p) {
  try {
    const st = fs.statSync(p);
    return { size: st.size, mtime: st.mtimeMs };
  } catch {
    return null;
  }
}

// Scheduled tasks (Windows) as {name, state, result, last}: read-only, Get-ScheduledTask and Get-ScheduledTaskInfo.
// `select` is a fixed filter from this file, never anything from the request.
function scheduledTasks(select) {
  if (!WIN) return [];
  const ps = `${select} | ForEach-Object { ` +
    "$i = $_ | Get-ScheduledTaskInfo; [pscustomobject]@{ name = $_.TaskName; state = [string]$_.State; " +
    "result = $i.LastTaskResult; last = if ($i.LastRunTime -and $i.LastRunTime.Year -gt 2000) { $i.LastRunTime.ToUniversalTime().ToString('o') } else { $null } } } | ConvertTo-Json -Compress";
  try {
    const raw = execFileSync('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', "$ProgressPreference='SilentlyContinue'; " + ps],
      { encoding: 'utf8', timeout: 20000, windowsHide: true }).trim();
    return raw ? [].concat(JSON.parse(raw)) : [];
  } catch {
    return [];
  }
}

function healthchecks() {
  // Scheduled tasks named <app>-healthcheck and their last result
  const tasks = scheduledTasks("Get-ScheduledTask -TaskName '*-healthcheck' -ErrorAction SilentlyContinue");
  return Object.fromEntries(tasks.map((t) => [t.name.replace(/-healthcheck$/, ''), t]));
}

function startupTasks() {
  // This account's own start-up tasks (pm2 resurrect, a screen lock...): run as the account this script runs as (the
  // one pm2 runs as), filed in a folder of their own (not the root, where updaters put theirs, nor \Microsoft\), with
  // a boot or sign-in trigger. Did they run after the last boot, and how did they finish
  return scheduledTasks("Get-ScheduledTask -ErrorAction SilentlyContinue | Where-Object { $_.TaskPath -ne '\\' -and " +
    "$_.TaskPath -notlike '\\Microsoft\\*' -and ([string]$_.Principal.UserId -split '\\\\')[-1] -eq $env:USERNAME -and " +
    "($_.Triggers | Where-Object { $_.CimClass.CimClassName -in 'MSFT_TaskLogonTrigger','MSFT_TaskBootTrigger' }) } | Select-Object -First 10")
    .map((t) => ({ task: t.name, state: t.state, result: t.result, last_run: t.last }));
}

function app(p, checks) {
  const e = p.pm2_env || {};
  const v = e.versioning || {};
  const hc = checks[p.name];
  return {
    name: p.name,
    status: e.status || '',
    exit_code: e.exit_code ?? null,
    restarts: e.restart_time || 0,
    unstable_restarts: e.unstable_restarts || 0,
    started_at: e.pm_uptime || null,
    autorestart: e.autorestart !== false,
    repo: v.url || '',
    commit: v.revision || '',
    branch: v.branch || '',
    error_log: fileInfo(e.pm_err_log_path),
    healthcheck: hc ? { task: hc.name, state: hc.state, result: hc.result, last_run: hc.last } : null,
  };
}

function tail(file, lines) {
  const info = fileInfo(file);
  if (!info || !info.size) return [];
  const fd = fs.openSync(file, 'r');
  try {
    const len = Math.min(info.size, TAIL_BYTES);
    const buf = Buffer.alloc(len);
    fs.readSync(fd, buf, 0, len, info.size - len);
    const all = buf.toString('utf8').split(/\r?\n/);
    if (len < info.size) all.shift(); // the first line is probably cut
    return all.filter((l) => l.trim()).slice(-lines);
  } finally {
    fs.closeSync(fd);
  }
}

const args = (process.env.SSH_ORIGINAL_COMMAND || process.argv.slice(2).join(' ')).trim().split(/\s+/).filter(Boolean);
const now = Date.now();

if (args[0] === 'list' && args.length === 1) {
  if (!daemonRunning()) out({ now, daemon: false, apps: [], saved: saved() });
  let list;
  try {
    list = jlist();
  } catch (e) {
    fail(`pm2 jlist failed (${e.code || e.name})`);
  }
  const checks = healthchecks();
  out({ now, daemon: true, apps: list.map((p) => app(p, checks)), saved: saved() });
} else if (args[0] === 'host' && args.length === 1) {
  // The machine, not pm2: when it last booted, and its start-up tasks. Never calls pm2.
  out({ now, boot: Math.round(now - os.uptime() * 1000), startup_tasks: startupTasks() });
} else if (args[0] === 'logs' && args.length === 3 && NAME.test(args[1]) && /^\d{1,3}$/.test(args[2])) {
  const lines = Math.max(1, Math.min(200, parseInt(args[2], 10)));
  if (!daemonRunning()) out({ name: args[1], source: 'none', lines: [] });
  let list;
  try {
    list = jlist();
  } catch (e) {
    fail(`pm2 jlist failed (${e.code || e.name})`);
  }
  const p = list.find((x) => x.name === args[1]);
  if (!p) out({ name: args[1], source: 'none', lines: [] });
  const e = p.pm2_env || {};
  const err = tail(e.pm_err_log_path, lines);
  if (err.length) out({ name: p.name, source: 'error log', lines: err });
  out({ name: p.name, source: 'output log', lines: tail(e.pm_out_log_path, lines) });
} else {
  fail('only "list", "host" and "logs NAME LINES" are answered here');
}
