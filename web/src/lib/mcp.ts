// MCP install definitions for Claude Code, ChatGPT (Codex), Pi, Cursor and OpenCode.

export const GIT_SOURCE = 'git+https://github.com/yigitkucuk/zerogrep';
export type AgentId = 'claude' | 'chatgpt' | 'opencode' | 'pi' | 'cursor';

export type AgentHarness = {
  id: AgentId;
  name: string;
  /** Shell command. Multi-line bash with `\` continuations is valid to paste as-is. */
  command?: { text: string; note: string };
  /** Native one-click install link (Cursor). */
  deepLink?: { label: string; href: string; note: string };
  config: { file: string; lang: 'json' | 'toml'; snippet: string };
};

type Launch = { command: string; args: string[]; pre: string; rest: string };

function launch(root: string): Launch {
  const rest = ['zerogrep', 'serve-mcp', '--root', root];
  return { command: 'uvx', args: ['--from', GIT_SOURCE, ...rest], pre: `uvx --from ${GIT_SOURCE}`, rest: rest.join(' ') };
}

function json(v: unknown, depth = 0): string {
  const pad = '  '.repeat(depth);
  if (Array.isArray(v)) {
    if (v.every((x) => x === null || typeof x !== 'object')) {
      const items = v.map((x) => JSON.stringify(x));
      const split = v.indexOf(GIT_SOURCE) + 1;
      // Long argument lists break after the package source, so no line needs to wrap.
      return split && depth > 2
        ? `[\n${pad}  ${items.slice(0, split).join(', ')},\n${pad}  ${items.slice(split).join(', ')}\n${pad}]`
        : `[${items.join(', ')}]`;
    }
    return `[\n${v.map((x) => `${pad}  ${json(x, depth + 1)}`).join(',\n')}\n${pad}]`;
  }
  if (v && typeof v === 'object') {
    const entries = Object.entries(v);
    if (!entries.length) return '{}';
    if (entries.length === 1 && typeof entries[0][1] === 'string') return `{ ${JSON.stringify(entries[0][0])}: ${JSON.stringify(entries[0][1])} }`;
    return `{\n${entries.map(([k, x]) => `${pad}  ${JSON.stringify(k)}: ${json(x, depth + 1)}`).join(',\n')}\n${pad}}`;
  }
  return JSON.stringify(v);
}

function toBase64(s: string) {
  let bin = '';
  new TextEncoder().encode(s).forEach((b) => (bin += String.fromCharCode(b)));
  return btoa(bin);
}

export function cursorDeepLink() {
  const { command, args } = launch('${workspaceFolder}');
  const config = { command, args, env: { SUBQ_API_KEY: '${env:SUBQ_API_KEY}' } };
  return `cursor://anysphere.cursor-deeplink/mcp/install?name=zerogrep&config=${encodeURIComponent(toBase64(JSON.stringify(config)))}`;
}

function shellCmd(head: string, env: string, l: Launch) {
  return [`${head} \\`, `  ${env} \\`, `  -- ${l.pre} \\`, `  ${l.rest}`].join('\n');
}

export function getHarnesses(): AgentHarness[] {
  const dot = launch('.');
  const pwd = launch('"$PWD"');
  const ws = launch('${workspaceFolder}');
  const dotJson = { command: dot.command, args: dot.args };
  const tomlArr = (xs: string[]) => `[${xs.map((x) => JSON.stringify(x)).join(', ')}]`;

  return [
    {
      id: 'claude',
      name: 'Claude Code',
      command: {
        text: shellCmd('claude mcp add zerogrep', '--env SUBQ_API_KEY=$SUBQ_API_KEY', pwd),
        note: 'Run from the repo root.',
      },
      config: {
        file: '.mcp.json',
        lang: 'json',
        snippet: json({ mcpServers: { zerogrep: { ...dotJson, env: { SUBQ_API_KEY: '${SUBQ_API_KEY}' } } } }),
      },
    },
    {
      id: 'chatgpt',
      name: 'ChatGPT (Codex)',
      command: {
        text: shellCmd('codex mcp add zerogrep', '--env SUBQ_API_KEY=$SUBQ_API_KEY', dot),
        note: 'Writes ~/.codex/config.toml.',
      },
      config: {
        file: '~/.codex/config.toml',
        lang: 'toml',
        snippet: [
          '[mcp_servers.zerogrep]',
          `command = ${JSON.stringify(dot.command)}`,
          `args = ${tomlArr(dot.args)}`,
          'env = { SUBQ_API_KEY = "sk-subq-..." }',
        ].join('\n'),
      },
    },
    {
      id: 'pi',
      name: 'Pi',
      command: {
        text: shellCmd('pi mcp add -l zerogrep', "--env SUBQ_API_KEY='${SUBQ_API_KEY}'", dot),
        note: 'Writes .pi/mcp.json. Drop -l for ~/.pi/agent/mcp.json.',
      },
      config: {
        file: '.pi/mcp.json',
        lang: 'json',
        snippet: json({
          $schema: 'https://pi.dev/schemas/mcp.schema.json',
          mcpServers: { zerogrep: { ...dotJson, env: { SUBQ_API_KEY: '${SUBQ_API_KEY}' } } },
        }),
      },
    },
    {
      id: 'cursor',
      name: 'Cursor',
      deepLink: {
        label: 'Add to Cursor',
        href: cursorDeepLink(),
        note: 'Opens Cursor and installs the server. Reads SUBQ_API_KEY from your environment.',
      },
      config: {
        file: '.cursor/mcp.json',
        lang: 'json',
        snippet: json({
          mcpServers: { zerogrep: { command: ws.command, args: ws.args, env: { SUBQ_API_KEY: '${env:SUBQ_API_KEY}' } } },
        }),
      },
    },
    {
      id: 'opencode',
      name: 'OpenCode',
      config: {
        file: 'opencode.json',
        lang: 'json',
        snippet: json({
          $schema: 'https://opencode.ai/config.json',
          mcp: {
            zerogrep: {
              type: 'local',
              command: [dot.command, ...dot.args],
              environment: { SUBQ_API_KEY: '{env:SUBQ_API_KEY}' },
              enabled: true,
            },
          },
        }),
      },
    },
  ];
}
