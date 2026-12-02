import { Suspense } from "react";
import type { Metadata } from "next";
import { CatalogSearchView } from "@/components/catalog/catalog-search";
import { AppShell } from "@/components/shared/app-shell";
import { LoadingState } from "@/components/shared/status-states";

export const metadata: Metadata = {
  title: "Catálogo | GraphU",
  description:
    "Explora grabaciones, artistas y álbumes canónicos (release-group) en el catálogo musical de GraphU.",
};

export default function CatalogoPage() {
  return (
    <AppShell
      title="Catálogo musical"
      subtitle="Busca canciones, artistas y álbumes canónicos (release-group) en MusicBrainz con sus ediciones, etiquetas y relaciones."
    >
      <Suspense fallback={<LoadingState message="Cargando buscador del catálogo…" />}>
        <CatalogSearchView />
      </Suspense>
    </AppShell>
  );
}
