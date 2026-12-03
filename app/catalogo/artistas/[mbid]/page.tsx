import Link from "next/link";
import type { Metadata } from "next";
import { notFound } from "next/navigation";
import { Suspense } from "react";
import { ArtistDetailView } from "@/components/catalog/entity-detail-views";
import { AppShell } from "@/components/shared/app-shell";
import { ErrorState, LoadingState } from "@/components/shared/status-states";
import {
  CatalogError,
  getCatalogArtistDetail,
} from "@/lib/music-library/catalog";

export const metadata: Metadata = {
  title: "Ficha de artista | GraphU",
};

async function ArtistDetailContent({
  params,
}: {
  params: Promise<{ mbid: string }>;
}) {
  const { mbid } = await params;

  let detail = null;
  let errorMessage: string | null = null;

  try {
    detail = await getCatalogArtistDetail(mbid);
  } catch (error) {
    if (error instanceof CatalogError && (error.status === 404 || error.status === 400)) {
      notFound();
    }
    errorMessage =
      error instanceof CatalogError
        ? error.message
        : "El catálogo musical no está disponible temporalmente.";
  }

  if (!detail) {
    return (
      <AppShell
        title="Ficha de artista"
        subtitle="Error al consultar el catálogo musical"
        actions={
          <Link
            href="/catalogo?type=artist"
            className="min-h-[40px] inline-flex items-center border border-[var(--olive)] px-3 py-1.5 text-xs font-bold uppercase text-[var(--clay)] hover:border-[var(--clay)]"
          >
            ← Volver al catálogo
          </Link>
        }
      >
        <ErrorState
          title="No se pudo cargar el artista"
          message={errorMessage ?? "El catálogo musical no está disponible temporalmente."}
        />
      </AppShell>
    );
  }

  return (
    <AppShell
      title={detail.name}
      subtitle={[detail.type ?? "Artista", detail.area || detail.country]
        .filter(Boolean)
        .join(" · ")}
      actions={
        <Link
          href="/catalogo?type=artist"
          className="min-h-[40px] inline-flex items-center border border-[var(--olive)] px-3 py-1.5 text-xs font-bold uppercase text-[var(--clay)] hover:border-[var(--clay)] hover:bg-[var(--clay)] hover:text-[var(--forest)]"
        >
          ← Catálogo
        </Link>
      }
    >
      <ArtistDetailView detail={detail} />
    </AppShell>
  );
}

export default function ArtistDetailPage({
  params,
}: {
  params: Promise<{ mbid: string }>;
}) {
  return (
    <Suspense
      fallback={
        <AppShell
          title="Ficha de artista"
          subtitle="Consultando catálogo musical…"
        >
          <LoadingState message="Cargando ficha de artista…" variant="songs" rows={4} />
        </AppShell>
      }
    >
      <ArtistDetailContent params={params} />
    </Suspense>
  );
}
