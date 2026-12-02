import type { Options } from "react-vis-graph-wrapper";

export type VisNetworkLike = {
  renderer?: unknown;
  redraw?: () => unknown;
  setOptions?: (options: Options) => unknown;
};

const guardedNetworks = new WeakSet<object>();

export function guardVisNetwork(network: VisNetworkLike | null | undefined) {
  if (!network || typeof network !== "object" || guardedNetworks.has(network)) return;
  guardedNetworks.add(network);
  if (typeof network.redraw === "function") {
    const original = network.redraw.bind(network);
    network.redraw = () => { if (network.renderer) return original(); };
  }
  if (typeof network.setOptions === "function") {
    const original = network.setOptions.bind(network);
    network.setOptions = (options: Options) => { if (network.renderer) return original(options); };
  }
}
