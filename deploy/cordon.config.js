// Cordon in front of the docker-ops tools. The agent reaches the lab only through this gateway.
// Plain JS (no imports) so it loads without @getcordon/policy installed next to it; the shape is CordonConfig.
//
// What it enforces, with what Cordon has today:
//  - a fixed tool list: anything docker-ops advertises beyond these (exec_in_container) is dropped and can't be called
//  - per-tool policy: reads and the two writes are allowed, everything else blocked
//  - call-graph: two writes in a row are blocked; the agent must read the container again in between
//  - rate limits: at most 2 restarts and 2 rollbacks a minute
//  - an audit log of every call (JSON lines, /audit/cordon-audit.log)
// Cordon can't check arguments yet, so docker-ops itself refuses protected containers.
//
// A second server, named by OPSAGENT_REMOTE_HOST (e.g. leo), is a production host, read-only: the same docker-ops in
// --read-only mode (it only has the three read tools, named <host>_*), reaching that host's Docker through an SSH
// tunnel to a proxy there that refuses every change (docker-socket-proxy, POST=0). Three layers, each enough on its
// own: no write tools here, a tunnel key that can only forward that one port, and a proxy that answers writes with 403.
// Without OPSAGENT_REMOTE_HOST there is no second server.

const env = {
  PATH: process.env.PATH,
  HOME: process.env.HOME || '/root',
  OPSAGENT_DB: process.env.OPSAGENT_DB || '',
  OPSAGENT_POLICY: process.env.OPSAGENT_POLICY || '',   // the site's protected list (config/policy.json)
  DOCKER_HOST: process.env.DOCKER_HOST || 'unix:///var/run/docker.sock',
  LANGGRAPH_STRICT_MSGPACK: 'true',
};
const writes = ['restart_container', 'rollback_container'];

// The same rule as src/opsagent/tools/gateway.py: the name becomes a tool prefix and part of every run's thread.
const remote = (process.env.OPSAGENT_REMOTE_HOST || '').trim();
if (remote && !/^[a-z][a-z0-9]{0,15}$/.test(remote)) {
  throw new Error(`OPSAGENT_REMOTE_HOST=${JSON.stringify(remote)}: use 1 to 16 lowercase letters and digits, starting with a letter`);
}
const readTools = ['list_containers', 'get_container', 'get_logs'].map((t) => `${remote}_${t}`);
const remoteServers = remote ? [{
  name: remote,
  transport: 'stdio',
  command: 'python',
  args: ['-m', 'opsagent.mcp_server.docker_ops', '--read-only', '--prefix', `${remote}_`],
  // no database: a read-only server has no ledger
  env: { ...env, OPSAGENT_DB: '', DOCKER_HOST: process.env.REMOTE_DOCKER_HOST || 'tcp://127.0.0.1:23750' },
  policy: 'block',
  knownTools: readTools,
  onUnknownTool: 'block',
  tools: Object.fromEntries(readTools.map((t) => [t, 'allow'])),
}] : [];

export default {
  agentId: 'governed-ops-agent',
  servers: [
    {
      name: 'docker',
      transport: 'stdio',
      command: 'python',
      args: ['-m', 'opsagent.mcp_server.docker_ops'],
      env,
      policy: 'block',
      knownTools: ['list_containers', 'get_container', 'get_logs', ...writes],
      onUnknownTool: 'block',
      tools: {
        list_containers: 'allow',
        get_container: 'allow',
        get_logs: 'allow',
        restart_container: 'allow',   // the person already approved it in the agent; Cordon checks the rest
        rollback_container: 'allow',
      },
    },
    ...remoteServers,
  ],
  callGraph: writes.flatMap((from) => writes.map((to) => ({
    from, to, action: 'block', reason: 'Read the container again before another write.',
  }))),
  rateLimit: {
    maxCallsPerMinute: 120,
    perTool: { restart_container: 2, rollback_container: 2 },
    onExceeded: 'block',
  },
  audit: { enabled: true, output: ['file'], filePath: '/audit/cordon-audit.log' },
  gateway: {
    transport: 'http',
    authToken: process.env.CORDON_GATEWAY_TOKEN,
    port: 7777,
    host: '127.0.0.1',
  },
};
