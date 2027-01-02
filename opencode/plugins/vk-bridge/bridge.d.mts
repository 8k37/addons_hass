import type { Plugin } from '@opencode/plugin';

export declare const EVENT_TYPES: readonly [
  'permission.asked', 'permission.replied', 'session.inbox.delivered',
  'session.step.started', 'session.step.first-token', 'session.step.streamed', 'session.step.ended',
  'session.text.delta', 'session.text.ended', 'session.tool.progress', 'session.tool.success', 'session.tool.failed',
  'session.execution.succeeded', 'session.execution.failed', 'session.execution.interrupted'
];
export interface BridgeOptions {
  enabled?: boolean;
  url?: string;
  apiToken?: string;
  directory?: string;
  instance?: string;
  allowPrivateHttp?: boolean;
  autoSchedule?: boolean;
}
export type BridgeContext = {
  session: Pick<Plugin.Context['session'], 'get' | 'list' | 'context' | 'interrupt'>;
  permission: Pick<Plugin.Context['permission'], 'list' | 'get' | 'reply'>;
  event: { subscribe(options: { signal: AbortSignal; types: typeof EVENT_TYPES | string[] }): AsyncIterable<unknown> };
};
export interface Bridge {
  readonly clientID?: string;
  start(): Promise<void>;
  tick(): Promise<void>;
  handleEvent(event: unknown): Promise<void>;
  stop(): Promise<void>;
}
export declare function readOptions(options?: BridgeOptions, env?: Record<string, string | undefined>): Required<Pick<BridgeOptions, 'enabled' | 'instance' | 'autoSchedule' | 'allowPrivateHttp'>> & BridgeOptions;
export declare function createBridge(input?: {
  ctx?: BridgeContext;
  options?: BridgeOptions;
  env?: Record<string, string | undefined>;
  clock?: { now(): number };
  http?: (path: string, init: { method: string; body?: Record<string, unknown>; signal: AbortSignal; headers: Record<string, string> }) => Promise<unknown>;
  canonicalize?: (path: string) => Promise<string>;
  instanceID?: string;
  fetch?: typeof globalThis.fetch;
}): Promise<Bridge>;
