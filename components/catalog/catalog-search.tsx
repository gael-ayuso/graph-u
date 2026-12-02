"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import React, { useCallback, useEffect, useRef, useState } from "react";
import type {
  CatalogAlbumSummary,
  CatalogArtistSummary,
  CatalogRecordingSummary,
  CatalogSearchEntityType,
  CatalogSearchResponse,
} from "@/lib/catalog-types";
import { CoverArt } from "@/components/shared/cover-art";
import {
  EmptyState,
  ErrorState,
  LoadingState,
} from "@/components/shared/status-states";

const PAGE_LIMIT = 15;
const MAX_OFFSET = 200;

const ENTITY_TABS: Array<{
  id: CatalogSearchEntityType;
  label: string;
  placeholder: string;
  helper: string;
}> = [
  {
    id: "recording",
    label: "Canciones",
    placeholder: "Ej. Reckoner, Paranoia, Bizarre Love Triangle…",
    helper: "Busca por título de grabación y opcionalmente filtra por artista.",
  },
  {
    id: "artist",
    label: "Artistas",
    placeholder: "Ej. Radiohead, Björk, Gustavo Cerati…",
    helper: "Explora fichas de artistas, discografía (release-groups) y relaciones.",
  },
  {
    id: "album",
    label: "Álbumes",
    placeholder: "Ej. In Rainbows, Bocanada, Homogenic…",
    helper: "Agrupa lanzamientos por álbum canónico (release-group) y sus ediciones.",
  },
];

function parseInitialType(raw: string | null): CatalogSearchEntityType {
  if (raw === "artist" || raw === "album" || raw === "recording") return raw;
  return "recording";
}

function parseInitialOffset(raw: string | null): number {
  if (!raw || !/^\d+$/.test(raw)) return 0;
  return Math.max(0, Math.min(MAX_OFFSET, Number(raw)));
}

function formatDuration(ms: number | null): string {
  if (!ms || ms <= 0) return "—";
  const totalSeconds = Math.floor(ms / 1000);
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return `${minutes}:${seconds.toString().padStart(2, "0")}`;
}

function hasValidQuery(
  type: CatalogSearchEntityType,
  q: string,
  artist: string
): boolean {
  const cleanQ = q.trim();
  const cleanArtist = type === "artist" ? "" : artist.trim();
  if (type === "artist") {
    return cleanQ.length >= 2;
  }
  if (!cleanQ && !cleanArtist) return false;
  if (cleanQ && cleanQ.length < 2) return false;
  if (cleanArtist && cleanArtist.length < 2) return false;
  return true;
}

function buildSearchApiUrl(paramsInput: {
  type: CatalogSearchEntityType;
  q: string;
  artist: string;
  offset: number;
  officialOnly: boolean;
}): string {
  const cleanQ = paramsInput.q.trim();
  const cleanArtist =
    paramsInput.type === "artist" ? "" : paramsInput.artist.trim();
  const urlParams = new URLSearchParams({
    type: paramsInput.type,
    q: cleanQ,
    limit: String(PAGE_LIMIT),
    offset: String(paramsInput.offset),
  });
  if (cleanArtist) urlParams.set("artist", cleanArtist);
  if (paramsInput.type !== "artist" && paramsInput.officialOnly) {
    urlParams.set("officialOnly", "true");
  }
  return `/api/catalog/search?${urlParams.toString()}`;
}

export function CatalogSearchView() {
  const router = useRouter();
  const searchParams = useSearchParams();

  const initialType = parseInitialType(searchParams.get("type"));
  const initialQ = (searchParams.get("q") ?? "").trim();
  const initialArtist = (searchParams.get("artist") ?? "").trim();
  const initialOffset = parseInitialOffset(searchParams.get("offset"));
  const initialOfficial = searchParams.get("officialOnly") === "true";
  const shouldAutoLoad = hasValidQuery(initialType, initialQ, initialArtist);

  const [entityType, setEntityType] =
    useState<CatalogSearchEntityType>(initialType);
  const [query, setQuery] = useState(initialQ);
  const [artistFilter, setArtistFilter] = useState(initialArtist);
  const [officialOnly, setOfficialOnly] = useState(initialOfficial);
  const [offset, setOffset] = useState(initialOffset);

  const [loading, setLoading] = useState(shouldAutoLoad);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<CatalogSearchResponse | null>(null);
  const [hasSearched, setHasSearched] = useState(shouldAutoLoad);

  const abortRef = useRef<AbortController | null>(null);
  const activeTab =
    ENTITY_TABS.find((tab) => tab.id === entityType) ?? ENTITY_TABS[0];

  const syncUrl = useCallback(
    (next: {
      type: CatalogSearchEntityType;
      q: string;
      artist: string;
      offset: number;
      officialOnly: boolean;
    }) => {
      const params = new URLSearchParams();
      params.set("type", next.type);
      if (next.q.trim()) params.set("q", next.q.trim());
      if (next.type !== "artist" && next.artist.trim()) {
        params.set("artist", next.artist.trim());
      }
      if (next.offset > 0) params.set("offset", String(next.offset));
      if (next.type !== "artist" && next.officialOnly) {
        params.set("officialOnly", "true");
      }
      router.replace(`/catalogo?${params.toString()}`, { scroll: false });
    },
    [router]
  );

  const runSearch = useCallback(
    async (paramsInput: {
      type: CatalogSearchEntityType;
      q: string;
      artist: string;
      offset: number;
      officialOnly: boolean;
    }) => {
      if (!hasValidQuery(paramsInput.type, paramsInput.q, paramsInput.artist)) {
        setError(
          paramsInput.type === "artist"
            ? "Escribe al menos 2 caracteres para buscar artistas."
            : `Escribe al menos 2 caracteres en ${
                paramsInput.type === "album"
                  ? "álbum o artista"
                  : "canción o artista"
              }.`
        );
        return;
      }

      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;

      setLoading(true);
      setError(null);
      setHasSearched(true);

      try {
        const res = await fetch(buildSearchApiUrl(paramsInput), {
          signal: controller.signal,
          cache: "no-store",
        });
        const payload = (await res.json().catch(() => null)) as
          | CatalogSearchResponse
          | { error?: string }
          | null;

        if (controller.signal.aborted) return;

        if (!res.ok) {
          const message =
            payload && "error" in payload && typeof payload.error === "string"
              ? payload.error
              : "No se pudo consultar el catálogo en este momento.";
          setError(message);
          setResult(null);
          return;
        }
        setResult(payload as CatalogSearchResponse);
        setError(null);
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") {
          return;
        }
        setError("Error de red al consultar el catálogo musical.");
        setResult(null);
      } finally {
        if (abortRef.current === controller) {
          setLoading(false);
        }
      }
    },
    []
  );

  useEffect(() => {
    if (!shouldAutoLoad) {
      return;
    }
    const controller = new AbortController();
    abortRef.current = controller;
    const url = buildSearchApiUrl({
      type: initialType,
      q: initialQ,
      artist: initialArtist,
      offset: initialOffset,
      officialOnly: initialOfficial,
    });

    fetch(url, { signal: controller.signal, cache: "no-store" })
      .then(async (res) => {
        const payload = (await res.json().catch(() => null)) as
          | CatalogSearchResponse
          | { error?: string }
          | null;
        if (controller.signal.aborted) return;
        if (!res.ok) {
          const message =
            payload && "error" in payload && typeof payload.error === "string"
              ? payload.error
              : "No se pudo consultar el catálogo en este momento.";
          setError(message);
          setResult(null);
          return;
        }
        setResult(payload as CatalogSearchResponse);
        setError(null);
      })
      .catch((err) => {
        if (err instanceof DOMException && err.name === "AbortError") {
          return;
        }
        setError("Error de red al consultar el catálogo musical.");
        setResult(null);
      })
      .finally(() => {
        if (abortRef.current === controller) {
          setLoading(false);
        }
      });

    return () => {
      controller.abort();
    };
    // Solo al montar con la URL inicial
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const handleSubmit = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const next = {
      type: entityType,
      q: query,
      artist: entityType === "artist" ? "" : artistFilter,
      offset: 0,
      officialOnly: entityType === "artist" ? false : officialOnly,
    };
    setOffset(0);
    syncUrl(next);
    void runSearch(next);
  };

  const handleTabChange = (nextType: CatalogSearchEntityType) => {
    setEntityType(nextType);
    setOffset(0);
    setError(null);
    setResult(null);
    setHasSearched(false);
    if (nextType === "artist") {
      setArtistFilter("");
    }
  };

  const handlePageChange = (nextOffset: number) => {
    if (
      !Number.isSafeInteger(nextOffset) ||
      nextOffset < 0 ||
      nextOffset > MAX_OFFSET ||
      nextOffset === offset
    ) {
      return;
    }
    const next = {
      type: entityType,
      q: query,
      artist: entityType === "artist" ? "" : artistFilter,
      offset: nextOffset,
      officialOnly: entityType === "artist" ? false : officialOnly,
    };
    setOffset(nextOffset);
    syncUrl(next);
    void runSearch(next);
  };

  return (
    <div className="space-y-6 font-mono text-[var(--cream)]">
      {/* Selector de entidad + formulario */}
      <section
        aria-label="Formulario de búsqueda de catálogo"
        className="border border-[var(--olive)] bg-[var(--forest)]/80 p-5 backdrop-blur-md"
      >
        <div className="mb-4 flex flex-wrap items-center justify-between gap-2 border-b border-[var(--olive)]/60 pb-4">
          <div
            role="tablist"
            aria-label="Tipo de entidad musical"
            className="flex flex-wrap gap-2"
          >
            {ENTITY_TABS.map((tab) => {
              const active = entityType === tab.id;
              return (
                <button
                  key={tab.id}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  onClick={() => handleTabChange(tab.id)}
                  className={`min-h-[44px] border px-4 py-2 text-xs font-bold uppercase tracking-wider transition-colors duration-150 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--clay)] ${
                    active
                      ? "border-[var(--clay)] bg-[var(--clay)] text-[var(--forest)]"
                      : "border-[var(--olive)] bg-[#1d2021] text-[var(--cream)] hover:border-[var(--clay)] hover:text-[var(--clay)]"
                  }`}
                >
                  {tab.label}
                </button>
              );
            })}
          </div>
          {result && (
            <span className="inline-flex w-fit items-center border border-[var(--olive)] bg-[#1d2021] px-2.5 py-1 text-xs uppercase tracking-wider text-[var(--cream)]/80">
              Fuente: {result.source === "local_db" ? "MusicBrainz local" : "API pública"}
            </span>
          )}
        </div>

        <form onSubmit={handleSubmit} className="space-y-4">
          <div className="grid grid-cols-1 gap-4 md:grid-cols-12">
            <div
              className={
                entityType === "artist" ? "md:col-span-9" : "md:col-span-6"
              }
            >
              <label
                htmlFor="catalog-query"
                className="mb-1.5 block text-xs uppercase tracking-wider text-[var(--cream)]/80"
              >
                {entityType === "artist"
                  ? "Nombre del artista"
                  : entityType === "album"
                    ? "Título del álbum"
                    : "Título de la canción"}
              </label>
              <input
                id="catalog-query"
                type="search"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder={activeTab.placeholder}
                maxLength={150}
                className="min-h-[44px] w-full border border-[var(--olive)] bg-[#1d2021] px-3 py-2 text-sm text-[var(--cream)] placeholder:text-[var(--olive)] focus:border-[var(--clay)] focus:outline-none"
              />
            </div>

            {entityType !== "artist" && (
              <div className="md:col-span-4">
                <label
                  htmlFor="catalog-artist"
                  className="mb-1.5 block text-xs uppercase tracking-wider text-[var(--cream)]/80"
                >
                  Artista (opcional)
                </label>
                <input
                  id="catalog-artist"
                  type="search"
                  value={artistFilter}
                  onChange={(e) => setArtistFilter(e.target.value)}
                  placeholder="Ej. Radiohead…"
                  maxLength={150}
                  className="min-h-[44px] w-full border border-[var(--olive)] bg-[#1d2021] px-3 py-2 text-sm text-[var(--cream)] placeholder:text-[var(--olive)] focus:border-[var(--clay)] focus:outline-none"
                />
              </div>
            )}

            <div
              className={`flex items-end ${
                entityType === "artist" ? "md:col-span-3" : "md:col-span-2"
              }`}
            >
              <button
                type="submit"
                disabled={loading}
                className="min-h-[44px] w-full border-2 border-[var(--copper)] bg-[var(--copper)] px-4 py-2 text-xs font-bold uppercase tracking-wider text-[var(--forest)] transition-colors duration-150 hover:border-[var(--clay)] hover:bg-[var(--clay)] disabled:cursor-not-allowed disabled:opacity-60 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--clay)]"
              >
                {loading ? "Buscando…" : "Buscar"}
              </button>
            </div>
          </div>

          <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
            <p className="text-xs text-[var(--cream)]/70">{activeTab.helper}</p>
            {entityType !== "artist" && (
              <label className="inline-flex cursor-pointer items-center gap-2 text-xs text-[var(--cream)]/85">
                <input
                  type="checkbox"
                  checked={officialOnly}
                  onChange={(e) => setOfficialOnly(e.target.checked)}
                  className="h-4 w-4 accent-[var(--clay)]"
                />
                <span>Solo lanzamientos oficiales (sin compilaciones/directos)</span>
              </label>
            )}
          </div>
        </form>
      </section>

      {/* Estados de carga, error o resultados */}
      {error && (
        <ErrorState
          title="No se pudo completar la búsqueda"
          message={error}
          onRetry={() =>
            void runSearch({
              type: entityType,
              q: query,
              artist: entityType === "artist" ? "" : artistFilter,
              offset,
              officialOnly: entityType === "artist" ? false : officialOnly,
            })
          }
        />
      )}

      {loading && (
        <LoadingState
          message={`Consultando ${activeTab.label.toLowerCase()} en MusicBrainz…`}
          variant="songs"
          rows={5}
        />
      )}

      {!loading && !error && !hasSearched && (
        <EmptyState
          eyebrow="[ LISTO PARA BUSCAR ]"
          title="Consulta canciones, artistas o álbumes"
          description="Selecciona una categoría arriba y escribe al menos 2 caracteres para explorar fichas detalladas, relaciones y ediciones."
        />
      )}

      {!loading && !error && hasSearched && result && result.items.length === 0 && (
        <EmptyState
          eyebrow="[ 0 RESULTADOS ]"
          title="Sin coincidencias en el catálogo"
          description="Prueba con otro término, revisa la ortografía o desactiva el filtro de lanzamientos oficiales."
        />
      )}

      {!loading && !error && result && result.items.length > 0 && (
        <section aria-label="Resultados de catálogo" className="space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--cream)]/80">
            <p className="tabular-nums">
              Mostrando{" "}
              <strong className="text-[var(--clay)]">
                {result.pagination.offset + 1}–
                {result.pagination.offset + result.pagination.count}
              </strong>{" "}
              resultados en {activeTab.label.toLowerCase()}
            </p>
            <div className="flex items-center gap-2">
              <button
                type="button"
                disabled={result.pagination.offset <= 0 || loading}
                onClick={() =>
                  handlePageChange(
                    Math.max(0, result.pagination.offset - PAGE_LIMIT)
                  )
                }
                className="min-h-[36px] border border-[var(--olive)] bg-[#1d2021] px-3 py-1.5 text-xs font-bold uppercase text-[var(--cream)] transition-colors hover:border-[var(--clay)] hover:text-[var(--clay)] disabled:cursor-not-allowed disabled:opacity-40"
              >
                ← Anterior
              </button>
              <button
                type="button"
                disabled={
                  !result.pagination.hasMore ||
                  result.pagination.nextOffset === null ||
                  loading
                }
                onClick={() => {
                  if (result.pagination.nextOffset !== null) {
                    handlePageChange(result.pagination.nextOffset);
                  }
                }}
                className="min-h-[36px] border border-[var(--olive)] bg-[#1d2021] px-3 py-1.5 text-xs font-bold uppercase text-[var(--cream)] transition-colors hover:border-[var(--clay)] hover:text-[var(--clay)] disabled:cursor-not-allowed disabled:opacity-40"
              >
                Siguiente →
              </button>
            </div>
          </div>

          <ul className="divide-y divide-[var(--olive)]/60 border border-[var(--olive)] bg-[var(--forest)]/80 backdrop-blur-md">
            {result.type === "recording" &&
              (result.items as CatalogRecordingSummary[]).map((item) => (
                <li
                  key={item.recordingMbid}
                  className="flex items-center justify-between gap-4 p-4 transition-colors hover:bg-[#32302f]/70"
                >
                  <div className="flex min-w-0 items-center gap-3.5">
                    <CoverArt
                      src={item.coverUrl}
                      alt={`Portada de ${item.title}`}
                      size={48}
                      entityType="recording"
                      label={item.title}
                      className="shrink-0"
                    />
                    <div className="min-w-0">
                      <Link
                        href={`/catalogo/canciones/${item.recordingMbid}`}
                        className="block truncate text-sm font-bold text-[var(--cream)] hover:text-[var(--clay)] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--clay)]"
                      >
                        {item.title}
                      </Link>
                      <div className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-[var(--cream)]/75">
                        {item.artistMbid ? (
                          <Link
                            href={`/catalogo/artistas/${item.artistMbid}`}
                            className="truncate hover:text-[var(--copper)] hover:underline"
                          >
                            {item.artistName}
                          </Link>
                        ) : (
                          <span className="truncate">{item.artistName}</span>
                        )}
                        {item.releaseTitle && (
                          <>
                            <span aria-hidden="true">·</span>
                            {item.releaseGroupMbid ? (
                              <Link
                                href={`/catalogo/albumes/${item.releaseGroupMbid}`}
                                className="truncate text-[var(--cream)]/65 hover:text-[var(--clay)] hover:underline"
                              >
                                {item.releaseTitle}
                              </Link>
                            ) : (
                              <span className="truncate text-[var(--cream)]/65">
                                {item.releaseTitle}
                              </span>
                            )}
                          </>
                        )}
                        {item.comment && (
                          <span className="border border-[var(--olive)] px-1.5 py-0.5 text-[10px] text-[var(--cream)]/70">
                            {item.comment}
                          </span>
                        )}
                      </div>
                    </div>
                  </div>
                  <div className="flex shrink-0 items-center gap-3">
                    <span className="text-xs tabular-nums text-[var(--cream)]/70">
                      {formatDuration(item.durationMs)}
                    </span>
                    <Link
                      href={`/catalogo/canciones/${item.recordingMbid}`}
                      className="border border-[var(--olive)] px-2.5 py-1.5 text-xs font-bold uppercase text-[var(--clay)] hover:border-[var(--clay)] hover:bg-[var(--clay)] hover:text-[var(--forest)]"
                    >
                      Ficha
                    </Link>
                  </div>
                </li>
              ))}

            {result.type === "artist" &&
              (result.items as CatalogArtistSummary[]).map((item) => (
                <li
                  key={item.artistMbid}
                  className="flex items-center justify-between gap-4 p-4 transition-colors hover:bg-[#32302f]/70"
                >
                  <div className="flex min-w-0 items-center gap-3.5">
                    <CoverArt
                      src={item.coverUrl}
                      alt={`Imagen de ${item.name}`}
                      size={48}
                      entityType="artist"
                      label={item.name}
                      className="shrink-0"
                    />
                    <div className="min-w-0">
                      <Link
                        href={`/catalogo/artistas/${item.artistMbid}`}
                        className="block truncate text-sm font-bold text-[var(--cream)] hover:text-[var(--clay)] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--clay)]"
                      >
                        {item.name}
                      </Link>
                      <div className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-[var(--cream)]/75">
                        {item.type && (
                          <span className="border border-[var(--olive)] px-1.5 py-0.5 text-[10px] uppercase">
                            {item.type}
                          </span>
                        )}
                        {(item.area || item.country) && (
                          <span>{item.area || item.country}</span>
                        )}
                        {item.beginYear && (
                          <span className="tabular-nums text-[var(--cream)]/65">
                            {item.beginYear}
                            {item.endYear
                              ? `–${item.endYear}`
                              : item.ended
                                ? "–fin"
                                : "–presente"}
                          </span>
                        )}
                        {item.comment && (
                          <span className="truncate text-[var(--cream)]/60">
                            ({item.comment})
                          </span>
                        )}
                      </div>
                    </div>
                  </div>
                  <Link
                    href={`/catalogo/artistas/${item.artistMbid}`}
                    className="shrink-0 border border-[var(--olive)] px-2.5 py-1.5 text-xs font-bold uppercase text-[var(--clay)] hover:border-[var(--clay)] hover:bg-[var(--clay)] hover:text-[var(--forest)]"
                  >
                    Ficha
                  </Link>
                </li>
              ))}

            {result.type === "album" &&
              (result.items as CatalogAlbumSummary[]).map((item) => (
                <li
                  key={item.releaseGroupMbid}
                  className="flex items-center justify-between gap-4 p-4 transition-colors hover:bg-[#32302f]/70"
                >
                  <div className="flex min-w-0 items-center gap-3.5">
                    <CoverArt
                      src={item.coverUrl}
                      alt={`Portada de ${item.title}`}
                      size={48}
                      entityType="recording"
                      label={item.title}
                      className="shrink-0"
                    />
                    <div className="min-w-0">
                      <Link
                        href={`/catalogo/albumes/${item.releaseGroupMbid}`}
                        className="block truncate text-sm font-bold text-[var(--cream)] hover:text-[var(--clay)] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--clay)]"
                      >
                        {item.title}
                      </Link>
                      <div className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-[var(--cream)]/75">
                        {item.artistMbid ? (
                          <Link
                            href={`/catalogo/artistas/${item.artistMbid}`}
                            className="truncate hover:text-[var(--copper)] hover:underline"
                          >
                            {item.artistName}
                          </Link>
                        ) : (
                          <span className="truncate">{item.artistName}</span>
                        )}
                        {item.primaryType && (
                          <span className="border border-[var(--olive)] px-1.5 py-0.5 text-[10px] uppercase text-[var(--clay)]">
                            {item.primaryType}
                          </span>
                        )}
                        {item.secondaryTypes.map((sec) => (
                          <span
                            key={sec}
                            className="border border-[var(--olive)]/70 px-1.5 py-0.5 text-[10px] uppercase text-[var(--cream)]/70"
                          >
                            {sec}
                          </span>
                        ))}
                        {item.firstReleaseDate && (
                          <span className="tabular-nums text-[var(--cream)]/65">
                            {item.firstReleaseDate}
                          </span>
                        )}
                      </div>
                    </div>
                  </div>
                  <Link
                    href={`/catalogo/albumes/${item.releaseGroupMbid}`}
                    className="shrink-0 border border-[var(--olive)] px-2.5 py-1.5 text-xs font-bold uppercase text-[var(--clay)] hover:border-[var(--clay)] hover:bg-[var(--clay)] hover:text-[var(--forest)]"
                  >
                    Álbum
                  </Link>
                </li>
              ))}
          </ul>
        </section>
      )}
    </div>
  );
}
