"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import dynamic from "next/dynamic";
import Link from "next/link";
import type { Network, Options } from "react-vis-graph-wrapper";
import type { CatalogRecordingDetail } from "@/lib/catalog-types";
import type { ExplorationBatch } from "@/lib/recommendation-exploration";
import { SELECTION_CAP } from "@/lib/recommendation-exploration";
import { isGraphExpansion, mergeExpansion } from "@/lib/relation-graph-state";
import { readSongs, snapshot, writeSongs } from "@/lib/saved-song-list";
import { RecommendationActions } from "@/components/recommendation-library";
import { useRecommendationExploration } from "@/components/recommendation-exploration-provider";
import { RecommendationCoverage } from "@/components/recommendation-coverage";
import { guardVisNetwork } from "@/lib/guard-vis-network";
import { LoadingState } from "@/components/shared/status-states";

const VisGraph = dynamic(() => import("./relation-visual").catch(() => ({
  default: () => <p role="status">No se pudo mostrar el grafo visual. Usa la lista de conexiones para continuar.</p>,
})), { ssr: false,
  loading: () => <LoadingState variant="graph" message="Cargando visualización del grafo..." /> });
const labels: Record<string, string> = {
  credited_artist: "acredita a", artist_recording: "grabación acreditada a",
  collaboration: "colaboró con", collaboration_reverse: "colaboración inversa con",
  member_of_band: "miembro de", member_of_band_reverse: "grupo del miembro",
};
const options: Options = {
  height: "100%", autoResize: true, physics: false,
  layout: { improvedLayout: false, randomSeed: 24 },
  edges: { arrows: { to: { enabled: true } }, color: { color: "#a89984", highlight: "#fabd2f" } },
  interaction: { hover: true, dragNodes: true, dragView: true, zoomView: true, keyboard: { enabled: true, bindToWindow: false } },
};

export function RelationExplorer({ batch }: { batch: ExplorationBatch }) {
  const original = batch.response.relationGraph!;
  const { state, select } = useRecommendationExploration();
  const [graph, setGraph] = useState(original);
  const [selected, setSelected] = useState(() => `recording:${batch.response.recommendations[0]?.song.id ?? ""}`);
  const [activeRecommendationId, setActiveRecommendationId] = useState(batch.response.recommendations[0]?.song.id ?? "");
  const [status, setStatus] = useState("");
  const [loading, setLoading] = useState(false);
  const [expansionTruncated, setExpansionTruncated] = useState(false);
  const [visualAvailable, setVisualAvailable] = useState(false);
  const request = useRef<AbortController | null>(null);
  const network = useRef<Network | null>(null);
  useEffect(() => () => { request.current?.abort(); request.current = null; network.current = null; }, []);

  const choose = useCallback((id: string, preserveExplanation = false) => {
    request.current?.abort(); request.current = null;
    const rec = batch.response.recommendations.find((item) => `recording:${item.song.id}` === id);
    if (rec && !preserveExplanation) setActiveRecommendationId(rec.song.id);
    setLoading(false); setStatus(""); setSelected(id);
  }, [batch.response.recommendations]);
  const node = graph.nodes.find((item) => item.id === selected);
  const recommendation = batch.response.recommendations.find((item) => `recording:${item.song.id}` === selected);
  const activeRecommendation = batch.response.recommendations.find((item) => item.song.id === activeRecommendationId);
  const connected = useMemo(() => graph.edges.filter((edge) => edge.source === selected || edge.target === selected), [graph.edges, selected]);
  const nodeNames = useMemo(() => new Map(graph.nodes.map((item) => [item.id, item.label])), [graph.nodes]);
  const pathIds = useMemo(() => new Set(activeRecommendation?.reasons.flatMap((reason) => reason.connectionIds ?? []) ?? []), [activeRecommendation]);
  const vis = useMemo(() => ({
    nodes: graph.nodes.map((item, index) => ({ id: item.id, label: item.label,
      x: Math.cos(index * 2.39996) * Math.sqrt(index) * 90,
      y: Math.sin(index * 2.39996) * Math.sqrt(index) * 90,
      shape: item.type === "artist" ? "dot" : "box", size: 12,
      color: { background: item.type === "artist" ? "#fe8019" : "#b8bb26", border: item.id === selected ? "#fbf1c7" : "#665c54" },
      font: { color: item.type === "artist" ? "#ebdbb2" : "#282828", size: 13 },
      title: item.type === "artist" ? "Artista" : "Grabación" })),
    edges: graph.edges.map((edge) => ({ id: edge.id, from: edge.source, to: edge.target,
      title: `${labels[edge.type] ?? edge.type} · ${edge.provenance === "observed" ? "observada" : "inversa derivada"}`,
      width: pathIds.has(edge.id) ? 3 : 1, color: { color: pathIds.has(edge.id) ? "#fabd2f" : "#665c54" } })),
  }), [graph, pathIds, selected]);
  const events = useMemo(() => ({ select: ({ nodes }: { nodes: string[] }) => { if (nodes[0]) choose(nodes[0]); } }), [choose]);
  const onNetwork = useCallback((value: Network) => { guardVisNetwork(value); network.current = value; setVisualAvailable(true); }, []);
  const onVisualFailure = useCallback(() => { network.current = null; setVisualAvailable(false); }, []);

  async function expand() {
    if (!node || loading) return;
    const controller = new AbortController(); request.current?.abort(); request.current = controller;
    setLoading(true); setStatus("");
    try {
      const query = new URLSearchParams({ type: node.type, mbid: node.mbid, version: original.version });
      const response = await fetch(`/api/graph/neighbors?${query}`, { signal: controller.signal, cache: "no-store" });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "No se pudieron cargar las relaciones.");
      if (controller.signal.aborted || request.current !== controller) return;
      if (!isGraphExpansion(data, original.version, node.id)) throw new Error("Las relaciones recibidas son incompatibles o el catálogo cambió. Inicia una exploración nueva.");
      const merged = mergeExpansion(graph, data);
      const added = merged.edges.length - graph.edges.length;
      setGraph(merged);
      setExpansionTruncated((value) => value || data.truncated || data.edges.some((edge) => !merged.edges.some((entry) => entry.id === edge.id)));
      setStatus(data.edges.length ? `Se añadieron ${added} relaciones nuevas.` : "No se encontraron relaciones adicionales para este nodo.");
    } catch (error) {
      if (!controller.signal.aborted && request.current === controller) setStatus(error instanceof Error ? error.message : "No se pudieron cargar las relaciones.");
    } finally {
      if (request.current === controller) { request.current = null; setLoading(false); }
    }
  }

  async function addRecording() {
    if (!node || node.type !== "recording" || loading) return;
    const controller = new AbortController(); request.current?.abort(); request.current = controller;
    setLoading(true); setStatus("");
    try {
      const response = await fetch(`/api/catalog/recordings/${node.mbid}`, { signal: controller.signal });
      if (!response.ok) throw new Error("No se pudo consultar la grabación.");
      const detail: CatalogRecordingDetail = await response.json();
      if (controller.signal.aborted || request.current !== controller) return;
      const song = { id: detail.recordingMbid, title: detail.title, artist: detail.artistName, release: null, duration: detail.durationMs, comment: detail.comment };
      const songs = readSongs(snapshot());
      const existing = songs.find((item) => item.id === song.id);
      const persisted = writeSongs([existing ?? song, ...songs.filter((item) => item.id !== song.id)]);
      setStatus(persisted ? "Grabación disponible en Mi lista para iniciar una exploración." : "Grabación añadida temporalmente a Mi lista; no se pudo guardar en este navegador.");
    } catch (error) {
      if (!controller.signal.aborted && request.current === controller) setStatus(error instanceof Error ? error.message : "No se pudo consultar la grabación.");
    } finally { if (request.current === controller) { request.current = null; setLoading(false); } }
  }

  return <section id="graph-panel" className="song-panel graph-panel" aria-labelledby="relation-title" aria-busy={loading}>
    <div className="song-panel-header"><h2 id="relation-title">Relaciones de la tanda</h2></div>
    <p className="list-note">Las flechas muestran relaciones dirigidas. El camino resaltado ilustra conexiones observadas; no descompone la puntuación PageRank del resultado. Las ampliaciones consultan el catálogo actual y no alteran el cálculo original.</p>
    {original.truncated && <p className="list-note">El grafo original alcanzó sus límites y puede omitir conexiones.</p>}
    {expansionTruncated && <p className="list-note">La ampliación alcanzó sus límites y puede omitir conexiones.</p>}
    {!graph.nodes.length ? <p className="song-empty">No hay relaciones para mostrar.</p> : <>
      <div className="graph-toolbar"><button className="demo-button demo-button-small" type="button" disabled={!visualAvailable} onClick={() => { if (network.current && (network.current as Network & { renderer?: unknown }).renderer) network.current.fit({ animation: false }); }}>Centrar grafo</button></div>
      <div className="graph-interactive">
        <div className="graph-song-actions">
          <label htmlFor="relation-node">Selecciona una grabación o artista</label>
          <select id="relation-node" value={node?.id ?? ""} onChange={(event) => choose(event.target.value)}>
            {!node && <option value="">Elige un nodo</option>}
            {graph.nodes.map((item) => <option key={item.id} value={item.id}>{item.label} · {item.type === "artist" ? "Artista" : "Grabación"}</option>)}
          </select>
          {node && <><h3>{node.label}</h3><p>{node.type === "artist" ? "Artista" : "Grabación"}</p>
            <Link href={`/catalogo/${node.type === "artist" ? "artistas" : "canciones"}/${node.mbid}`}>Abrir ficha</Link>{" "}
            <button type="button" className="demo-button demo-button-small" disabled={loading} onClick={() => void expand()}>Cargar relaciones</button>{" "}
            {node.type === "recording" && <button type="button" className="demo-button demo-button-small" disabled={loading} onClick={() => void addRecording()}>Usar desde Mi lista</button>}
            {node.type === "artist" && <p className="list-note">Para usar este artista como punto de partida, selecciona una de sus grabaciones y añádela a Mi lista.</p>}
            {recommendation && <><p>PageRank {recommendation.score.toPrecision(3)}</p>
              <label className="exploration-check"><input type="checkbox" checked={state.selectedIds.includes(recommendation.song.id)} disabled={!!state.pending || (!state.selectedIds.includes(recommendation.song.id) && state.selectedIds.length >= SELECTION_CAP)} onChange={(event) => select(recommendation.song.id, event.target.checked)} /> Elegir para ampliar recomendaciones</label>
              <RecommendationActions recommendation={recommendation} requestId={batch.requestId} showStatus />
            </>}
          </>}
          <p role="status" aria-live="polite">{loading ? "Consultando relaciones…" : status}</p>
        </div>
        <div className="graph-canvas" role="group" aria-label="Grafo visual de relaciones"><VisGraph graph={vis} options={options} events={events} getNetwork={onNetwork} onVisualFailure={onVisualFailure} /></div>
      </div>
      {activeRecommendation && <div><h3>Camino ilustrativo hacia {activeRecommendation.song.title}</h3>{activeRecommendation.reasons.map((reason) => <ol key={reason.seedId}>{reason.connectionIds?.map((id) => {
        const edge = original.edges.find((entry) => entry.id === id);
        if (!edge) return null;
        const target = original.nodes.find((entry) => entry.id === edge.target);
        if (!target) return null;
        return <li key={id}>{nodeNames.get(edge.source)} → {target.label} ({labels[edge.type] ?? edge.type}) <button type="button" onClick={() => choose(target.id, true)}>Seleccionar {target.label}</button>{" "}<Link href={`/catalogo/${target.type === "artist" ? "artistas" : "canciones"}/${target.mbid}`}>Abrir ficha de {target.label}</Link></li>;
      })}</ol>)}</div>}
      {node && <div><h3>Conexiones de {node.label}</h3>{connected.length ? <ul>{connected.map((edge) => {
        const other = edge.source === selected ? edge.target : edge.source;
        return <li key={edge.id}><span>{nodeNames.get(edge.source)} → {nodeNames.get(edge.target)} ({labels[edge.type] ?? edge.type}; {edge.provenance === "observed" ? "observada" : "inversa derivada"}) </span><button type="button" onClick={() => choose(other)}>Seleccionar {nodeNames.get(other)}</button></li>;
      })}</ul> : <p>No hay conexiones visibles para este nodo.</p>}</div>}
    </>}
    <RecommendationCoverage results={batch.response.seedResults} seeds={batch.inputs} />
  </section>;
}
