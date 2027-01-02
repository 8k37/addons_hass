import { Plugin } from '@opencode/plugin';
import { createBridge, EVENT_TYPES } from './bridge.mjs';

// V2 only. No client/server V1 fallback and no prompt, generate, or permission-rule hooks.
export default Plugin.define({
  id: 'addons-hass-vk-bridge',
  async setup(ctx) {
    const bridge = await createBridge({
      options: ctx.options,
      ctx: {
        session: {
          get: (input, options) => ctx.session.get(input, options),
          list: (input, options) => ctx.session.list(input, options),
          context: (input, options) => ctx.session.context(input, options),
          interrupt: (input, options) => ctx.session.interrupt(input, options),
        },
        permission: {
          list: (input, options) => ctx.permission.list(input, options),
          get: (input, options) => ctx.permission.get(input, options),
          reply: (input, options) => ctx.permission.reply(input, options),
        },
        event: {
          subscribe: ({ signal }) => ctx.event.subscribe({ types: [...EVENT_TYPES], signal }),
        },
      },
    });
    try { await bridge.start(); }
    catch { await bridge.stop(); throw new Error('VK bridge initialization failed; check V2 compatibility and nonsecret settings'); }
    return () => bridge.stop();
  },
});
