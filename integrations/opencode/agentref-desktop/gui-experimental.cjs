'use strict';

// OpenCode evaluates the same entry in the renderer and the main process.
const { Command, Ipc, Plugin } = require('@opencode/plugin/gui');
const { Schema } = require('effect');

const agents = ['claude', 'codex', 'grok', 'opencode', 'antigravity', 'dsh'];
const pageSize = 50;
const sessionRow = Schema.Struct({ ref: Schema.String, title: Schema.String, description: Schema.String });
const bridge = Ipc.define({
  id: 'agentref-desktop.sessions',
  methods: {
    list: {
      input: Schema.Struct({ agent: Schema.String, offset: Schema.Number }),
      output: Schema.Struct({ rows: Schema.Array(sessionRow), more: Schema.Boolean, incomplete: Schema.Boolean }),
    },
    context: { input: Schema.String, output: Schema.String },
  },
});

function setup(ctx) {
  const api = ctx.main(bridge);
  let active;
  async function pick() {
    const session = ctx.sessions.current();
    const composer = ctx.screen.current()?.composer;
    if (!session || !composer?.quotable()) return;
    const sessionId = session.id;
    const serverId = session.server.id;
    active?.abort();
    const controller = new AbortController();
    active = controller;
    const { signal } = controller;
    const current = () => !signal.aborted && ctx.sessions.current()?.id === sessionId
      && ctx.sessions.current()?.server.id === serverId && ctx.screen.current()?.composer.quotable();
    try {
      const agent = await ctx.dialogs.select({
        title: '引用哪个 Agent 的会话？', options: agents.map(value => ({ title: value, value })),
      });
      if (!current() || !agents.includes(agent)) return;
      for (let offset = 0; current(); offset += pageSize) {
        const page = await api.list({ agent, offset }, { signal });
        if (!current()) return;
        if (!page.rows.length) {
          ctx.toast.show({ title: page.incomplete ? '索引不完整，未找到可显示的会话' : '没有找到会话' });
          return;
        }
        const options = page.rows.map(row => ({ title: row.title, description: row.description, value: row.ref }));
        if (page.more) options.push({ title: '下一页', value: 'next' });
        const ref = await ctx.dialogs.select({
          title: agent + ' 会话' + (page.incomplete ? ' · 索引不完整' : ''), options,
        });
        if (!current()) return;
        if (ref === 'next' && page.more) continue;
        const selected = page.rows.find(row => row.ref === ref);
        if (!selected) return;
        const content = await api.context(selected.ref, { signal });
        if (!current()) return;
        ctx.screen.current().composer.attach({
          type: 'quote', commentID: crypto.randomUUID(), text: content,
          source: { label: selected.title, icon: 'console', subject: 'AgentRef session ' + selected.ref },
        });
        return;
      }
    } catch (error) {
      if (current()) ctx.toast.show({ variant: 'error', title: '引用会话失败', description: error.message });
    } finally {
      if (active === controller) active = undefined;
    }
  }
  ctx.add(Command, () => ({ id: 'pick', title: 'AgentRef · 引用会话', run: pick }));
  return () => active?.abort();
}

function main(ctx) {
  const { execFile } = require('node:child_process');
  const { promisify } = require('node:util');
  const exec = promisify(execFile);
  const command = ctx.options?.command || process.env.AGENTREF_COMMAND || 'agentref';
  const run = async (args, signal) => {
    try {
      return await exec(command, args, { signal, encoding: 'utf8', timeout: 30000, windowsHide: true, maxBuffer: 8 * 1024 * 1024 });
    } catch {
      throw new Error('请检查 AgentRef 可执行文件路径，以及所选会话是否仍可读取。');
    }
  };
  ctx.provide(bridge, {
    async list({ agent, offset }, { signal }) {
      if (!agents.includes(agent) || !Number.isInteger(offset) || offset < 0 || offset > 1000000) {
        throw new Error('无效的来源或页码');
      }
      const { stdout, stderr } = await run(['sessions', '--agent', agent, '--json', '--limit', String(pageSize + 1), '--offset', String(offset)], signal);
      const data = JSON.parse(stdout);
      if (!Array.isArray(data) || data.some(row => row.agent !== agent || !row.ref?.startsWith(agent + ':'))) {
        throw new Error('AgentRef 返回了无效的会话列表');
      }
      const rows = data.slice(0, pageSize).map(row => ({
        ref: row.ref, title: row.title || row.ref, description: [row.cwd, row.updatedAt].filter(Boolean).join(' · '),
      }));
      return { rows, more: data.length > pageSize, incomplete: Boolean(stderr.trim()) };
    },
    async context(ref, { signal }) {
      const agent = ref.split(':', 1)[0];
      if (!agents.includes(agent) || !ref.slice(agent.length + 1) || ref.length > 512 || !ref.startsWith(agent + ':')) {
        throw new Error('无效的会话引用');
      }
      const { stdout } = await run(['context', ref, '--agent', agent, '--exact'], signal);
      if (!stdout.trim()) throw new Error('所选会话没有可引用的上下文');
      return stdout;
    },
  });
}

exports.default = Plugin.define({ setup, main });
