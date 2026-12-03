"use client";

import { Component, type ComponentProps, type ReactNode } from "react";
import VisGraph from "react-vis-graph-wrapper";

class VisualFallback extends Component<{ children: ReactNode; onFailure: () => void }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  componentDidCatch() { this.props.onFailure(); }
  render() {
    return this.state.failed
      ? <p role="status">No se pudo mostrar el grafo visual. Usa la lista de conexiones para continuar.</p>
      : this.props.children;
  }
}

export default function RelationVisual({ onVisualFailure, ...props }: ComponentProps<typeof VisGraph> & { onVisualFailure: () => void }) {
  return <VisualFallback onFailure={onVisualFailure}><VisGraph {...props} /></VisualFallback>;
}
