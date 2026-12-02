import Link from "next/link";
import type {
  CatalogAlbumDetail,
  CatalogArtistDetail,
  CatalogRecordingDetail,
  CatalogTag,
} from "@/lib/catalog-types";
import { CoverArt } from "@/components/shared/cover-art";

function formatDuration(ms: number | null): string {
  if (!ms || ms <= 0) return "—";
  const totalSeconds = Math.floor(ms / 1000);
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return `${minutes}:${seconds.toString().padStart(2, "0")}`;
}

function TagChips({ tags }: { tags: CatalogTag[] }) {
  if (!tags.length) {
    return (
      <p className="text-xs text-[var(--cream)]/60">
        Sin etiquetas comunitarias registradas.
      </p>
    );
  }
  return (
    <ul className="flex flex-wrap gap-2">
      {tags.map((tag) => (
        <li
          key={tag.name}
          className="inline-flex items-center gap-1.5 border border-[var(--olive)] bg-[#1d2021] px-2.5 py-1 text-xs text-[var(--cream)]"
        >
          <span>#{tag.name}</span>
          <span className="tabular-nums text-[10px] text-[var(--clay)]">
            {tag.count}
          </span>
        </li>
      ))}
    </ul>
  );
}

export function RecordingDetailView({
  detail,
}: {
  detail: CatalogRecordingDetail;
}) {
  return (
    <div className="space-y-6 font-mono text-[var(--cream)]">
      <section className="flex flex-col gap-5 border border-[var(--olive)] bg-[var(--forest)]/85 p-6 backdrop-blur-md sm:flex-row sm:items-start">
        <CoverArt
          src={detail.coverUrl}
          alt={`Portada de ${detail.title}`}
          size={128}
          entityType="recording"
          label={detail.title}
          className="shrink-0"
        />
        <div className="min-w-0 flex-1 space-y-2">
          <div className="flex flex-wrap items-center gap-2 text-xs uppercase tracking-wider">
            <span className="border border-[var(--clay)] px-2 py-0.5 font-bold text-[var(--clay)]">
              Grabación
            </span>
            <span className="border border-[var(--olive)] px-2 py-0.5 text-[var(--cream)]/70">
              {detail.source === "local_db" ? "Catálogo local" : "API pública"}
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-x-1 text-sm text-[var(--cream)]/90">
            {detail.artists.length > 0 ? (
              detail.artists.map((credit, idx) => (
                <span key={`${credit.artistMbid}-${idx}`}>
                  <Link
                    href={`/catalogo/artistas/${credit.artistMbid}`}
                    className="font-bold text-[var(--copper)] hover:underline"
                  >
                    {credit.name}
                  </Link>
                  {credit.joinPhrase}
                </span>
              ))
            ) : (
              <span>{detail.artistName}</span>
            )}
          </div>
          <dl className="grid grid-cols-1 gap-x-6 gap-y-2 pt-2 text-xs sm:grid-cols-3">
            <div>
              <dt className="uppercase text-[var(--olive)]">Duración</dt>
              <dd className="mt-0.5 tabular-nums font-bold">
                {formatDuration(detail.durationMs)}
              </dd>
            </div>
            <div>
              <dt className="uppercase text-[var(--olive)]">MBID canónico</dt>
              <dd className="mt-0.5 break-all text-[var(--cream)]/80">
                {detail.recordingMbid}
              </dd>
            </div>
            {detail.comment && (
              <div>
                <dt className="uppercase text-[var(--olive)]">Desambiguación</dt>
                <dd className="mt-0.5 text-[var(--cream)]/85">{detail.comment}</dd>
              </div>
            )}
          </dl>
        </div>
      </section>

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
        <section className="space-y-3 border border-[var(--olive)] bg-[var(--forest)]/80 p-5 lg:col-span-5">
          <h2 className="text-xs font-bold uppercase tracking-widest text-[var(--clay)]">
            Etiquetas ({detail.tags.length})
          </h2>
          <TagChips tags={detail.tags} />

          {detail.isrc.length > 0 && (
            <div className="border-t border-[var(--olive)]/60 pt-4">
              <h3 className="mb-2 text-xs font-bold uppercase tracking-widest text-[var(--cream)]/80">
                Códigos ISRC
              </h3>
              <ul className="flex flex-wrap gap-1.5">
                {detail.isrc.map((code) => (
                  <li
                    key={code}
                    className="border border-[var(--olive)] bg-[#1d2021] px-2 py-0.5 text-xs tabular-nums"
                  >
                    {code}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </section>

        <section className="space-y-3 border border-[var(--olive)] bg-[var(--forest)]/80 p-5 lg:col-span-7">
          <h2 className="text-xs font-bold uppercase tracking-widest text-[var(--clay)]">
            Ediciones (releases) y álbumes ({detail.releases.length})
          </h2>
          {detail.releases.length === 0 ? (
            <p className="text-xs text-[var(--cream)]/60">
              No se registran lanzamientos asociados a esta grabación.
            </p>
          ) : (
            <ul className="divide-y divide-[var(--olive)]/50">
              {detail.releases.map((rel) => (
                <li
                  key={rel.releaseMbid}
                  className="flex flex-col gap-1 py-3 sm:flex-row sm:items-center sm:justify-between"
                >
                  <div className="min-w-0">
                    <Link
                      href={`/catalogo/albumes/${rel.releaseGroupMbid}`}
                      className="block truncate text-sm font-bold text-[var(--cream)] hover:text-[var(--clay)] hover:underline"
                    >
                      {rel.releaseGroupTitle || rel.title}
                    </Link>
                    <p className="text-xs text-[var(--cream)]/70">
                      Edición: {rel.title}
                      {rel.status ? ` · ${rel.status}` : ""}
                      {rel.primaryType ? ` · ${rel.primaryType}` : ""}
                    </p>
                  </div>
                  <div className="flex shrink-0 items-center gap-3 text-xs tabular-nums text-[var(--cream)]/70">
                    <span>{rel.date ?? "Sin fecha"}</span>
                    <Link
                      href={`/catalogo/albumes/${rel.releaseGroupMbid}`}
                      className="border border-[var(--olive)] px-2 py-1 text-[10px] font-bold uppercase text-[var(--clay)] hover:border-[var(--clay)]"
                    >
                      Ver álbum
                    </Link>
                  </div>
                </li>
              ))}
            </ul>
          )}
        </section>
      </div>
    </div>
  );
}

export function ArtistDetailView({ detail }: { detail: CatalogArtistDetail }) {
  return (
    <div className="space-y-6 font-mono text-[var(--cream)]">
      <section className="flex flex-col gap-5 border border-[var(--olive)] bg-[var(--forest)]/85 p-6 backdrop-blur-md sm:flex-row sm:items-start">
        <CoverArt
          src={detail.coverUrl}
          alt={`Imagen representativa de ${detail.name}`}
          size={128}
          entityType="artist"
          label={detail.name}
          className="shrink-0"
        />
        <div className="min-w-0 flex-1 space-y-2">
          <div className="flex flex-wrap items-center gap-2 text-xs uppercase tracking-wider">
            <span className="border border-[var(--copper)] px-2 py-0.5 font-bold text-[var(--copper)]">
              {detail.type ?? "Artista"}
            </span>
            <span className="border border-[var(--olive)] px-2 py-0.5 text-[var(--cream)]/70">
              {detail.source === "local_db" ? "Catálogo local" : "API pública"}
            </span>
          </div>
          {detail.comment && (
            <p className="text-sm text-[var(--cream)]/80">{detail.comment}</p>
          )}
          <dl className="grid grid-cols-1 gap-x-6 gap-y-2 pt-2 text-xs sm:grid-cols-4">
            <div>
              <dt className="uppercase text-[var(--olive)]">Origen</dt>
              <dd className="mt-0.5 font-bold">
                {detail.area || detail.country || "—"}
              </dd>
            </div>
            <div>
              <dt className="uppercase text-[var(--olive)]">Actividad</dt>
              <dd className="mt-0.5 tabular-nums font-bold">
                {detail.beginYear
                  ? `${detail.beginYear}–${
                      detail.endYear ?? (detail.ended ? "fin" : "presente")
                    }`
                  : "—"}
              </dd>
            </div>
            <div>
              <dt className="uppercase text-[var(--olive)]">Ordenación</dt>
              <dd className="mt-0.5">{detail.sortName ?? "—"}</dd>
            </div>
            <div>
              <dt className="uppercase text-[var(--olive)]">MBID canónico</dt>
              <dd className="mt-0.5 break-all text-[var(--cream)]/80">
                {detail.artistMbid}
              </dd>
            </div>
          </dl>
        </div>
      </section>

      <section className="space-y-3 border border-[var(--olive)] bg-[var(--forest)]/80 p-5">
        <h2 className="text-xs font-bold uppercase tracking-widest text-[var(--clay)]">
          Etiquetas del artista ({detail.tags.length})
        </h2>
        <TagChips tags={detail.tags} />
      </section>

      <section className="space-y-4 border border-[var(--olive)] bg-[var(--forest)]/80 p-5">
        <h2 className="text-xs font-bold uppercase tracking-widest text-[var(--clay)]">
          Discografía canónica — release-groups ({detail.albums.length})
        </h2>
        {detail.albums.length === 0 ? (
          <p className="text-xs text-[var(--cream)]/60">
            No se encontraron álbumes asociados a este artista.
          </p>
        ) : (
          <ul className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {detail.albums.map((album) => (
              <li
                key={album.releaseGroupMbid}
                className="flex items-center gap-3 border border-[var(--olive)]/70 bg-[#1d2021] p-3 transition-colors hover:border-[var(--clay)]"
              >
                <CoverArt
                  src={album.coverUrl}
                  alt={`Portada de ${album.title}`}
                  size={52}
                  entityType="recording"
                  label={album.title}
                  className="shrink-0"
                />
                <div className="min-w-0 flex-1">
                  <Link
                    href={`/catalogo/albumes/${album.releaseGroupMbid}`}
                    className="block truncate text-sm font-bold text-[var(--cream)] hover:text-[var(--clay)]"
                  >
                    {album.title}
                  </Link>
                  <p className="mt-0.5 text-xs text-[var(--cream)]/70 tabular-nums">
                    {[album.primaryType, album.firstReleaseDate]
                      .filter(Boolean)
                      .join(" · ") || "Álbum"}
                  </p>
                </div>
              </li>
            ))}
          </ul>
        )}
      </section>

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
        <section className="space-y-3 border border-[var(--olive)] bg-[var(--forest)]/80 p-5 lg:col-span-7">
          <h2 className="text-xs font-bold uppercase tracking-widest text-[var(--clay)]">
            Grabaciones destacadas ({detail.topRecordings.length})
          </h2>
          {detail.topRecordings.length === 0 ? (
            <p className="text-xs text-[var(--cream)]/60">
              No se encontraron grabaciones destacadas.
            </p>
          ) : (
            <ul className="divide-y divide-[var(--olive)]/50">
              {detail.topRecordings.map((rec) => (
                <li
                  key={rec.recordingMbid}
                  className="flex items-center justify-between gap-3 py-2.5"
                >
                  <div className="min-w-0">
                    <Link
                      href={`/catalogo/canciones/${rec.recordingMbid}`}
                      className="block truncate text-sm font-bold text-[var(--cream)] hover:text-[var(--clay)]"
                    >
                      {rec.title}
                    </Link>
                    {rec.releaseTitle && (
                      <p className="truncate text-xs text-[var(--cream)]/65">
                        {rec.releaseTitle}
                      </p>
                    )}
                  </div>
                  <span className="shrink-0 text-xs tabular-nums text-[var(--cream)]/70">
                    {formatDuration(rec.durationMs)}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </section>

        <section className="space-y-3 border border-[var(--olive)] bg-[var(--forest)]/80 p-5 lg:col-span-5">
          <h2 className="text-xs font-bold uppercase tracking-widest text-[var(--clay)]">
            Relaciones musicales ({detail.relations.length})
          </h2>
          {detail.relations.length === 0 ? (
            <p className="text-xs text-[var(--cream)]/60">
              Sin relaciones entre artistas registradas.
            </p>
          ) : (
            <ul className="divide-y divide-[var(--olive)]/50">
              {detail.relations.map((rel, idx) => (
                <li
                  key={`${rel.targetMbid}-${rel.type}-${idx}`}
                  className="flex items-center justify-between gap-3 py-2.5 text-xs"
                >
                  <Link
                    href={`/catalogo/artistas/${rel.targetMbid}`}
                    className="truncate font-bold text-[var(--cream)] hover:text-[var(--copper)] hover:underline"
                  >
                    {rel.targetName}
                  </Link>
                  <span className="shrink-0 border border-[var(--olive)] px-2 py-0.5 text-[10px] uppercase text-[var(--cream)]/80">
                    {rel.type}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </section>
      </div>
    </div>
  );
}

export function AlbumDetailView({ detail }: { detail: CatalogAlbumDetail }) {
  return (
    <div className="space-y-6 font-mono text-[var(--cream)]">
      <section className="flex flex-col gap-5 border border-[var(--olive)] bg-[var(--forest)]/85 p-6 backdrop-blur-md sm:flex-row sm:items-start">
        <CoverArt
          src={detail.coverUrl}
          alt={`Portada del álbum ${detail.title}`}
          size={128}
          entityType="recording"
          label={detail.title}
          className="shrink-0"
        />
        <div className="min-w-0 flex-1 space-y-2">
          <div className="flex flex-wrap items-center gap-2 text-xs uppercase tracking-wider">
            <span className="border border-[var(--clay)] px-2 py-0.5 font-bold text-[var(--clay)]">
              {detail.primaryType ?? "Release-group"}
            </span>
            {detail.secondaryTypes.map((sec) => (
              <span
                key={sec}
                className="border border-[var(--olive)] px-2 py-0.5 text-[var(--cream)]/80"
              >
                {sec}
              </span>
            ))}
            <span className="border border-[var(--olive)] px-2 py-0.5 text-[var(--cream)]/70">
              {detail.source === "local_db" ? "Catálogo local" : "API pública"}
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-x-1 text-sm">
            {detail.artists.length > 0 ? (
              detail.artists.map((credit, idx) => (
                <span key={`${credit.artistMbid}-${idx}`}>
                  <Link
                    href={`/catalogo/artistas/${credit.artistMbid}`}
                    className="font-bold text-[var(--copper)] hover:underline"
                  >
                    {credit.name}
                  </Link>
                  {credit.joinPhrase}
                </span>
              ))
            ) : (
              <span>{detail.artistName}</span>
            )}
          </div>
          <dl className="grid grid-cols-1 gap-x-6 gap-y-2 pt-2 text-xs sm:grid-cols-3">
            <div>
              <dt className="uppercase text-[var(--olive)]">
                Primera publicación
              </dt>
              <dd className="mt-0.5 tabular-nums font-bold">
                {detail.firstReleaseDate ?? "—"}
              </dd>
            </div>
            <div>
              <dt className="uppercase text-[var(--olive)]">
                Ediciones registradas
              </dt>
              <dd className="mt-0.5 tabular-nums font-bold">
                {detail.releases.length}
              </dd>
            </div>
            <div>
              <dt className="uppercase text-[var(--olive)]">
                Release-group MBID
              </dt>
              <dd className="mt-0.5 break-all text-[var(--cream)]/80">
                {detail.releaseGroupMbid}
              </dd>
            </div>
          </dl>
        </div>
      </section>

      <section className="space-y-3 border border-[var(--olive)] bg-[var(--forest)]/80 p-5">
        <h2 className="text-xs font-bold uppercase tracking-widest text-[var(--clay)]">
          Etiquetas ({detail.tags.length})
        </h2>
        <TagChips tags={detail.tags} />
      </section>

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
        <section className="space-y-3 border border-[var(--olive)] bg-[var(--forest)]/80 p-5 lg:col-span-7">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-xs font-bold uppercase tracking-widest text-[var(--clay)]">
              Lista de pistas ({detail.tracks.length})
            </h2>
            {detail.representativeRelease && (
              <span className="text-[11px] text-[var(--cream)]/70">
                Edición representativa: {detail.representativeRelease.title}
                {detail.representativeRelease.date
                  ? ` (${detail.representativeRelease.date})`
                  : ""}
              </span>
            )}
          </div>
          {detail.tracks.length === 0 ? (
            <p className="text-xs text-[var(--cream)]/60">
              No hay pistas disponibles para la edición representativa.
            </p>
          ) : (
            <ol className="divide-y divide-[var(--olive)]/50">
              {detail.tracks.map((track) => (
                <li
                  key={`${track.discNumber}-${track.position}-${track.recordingMbid}`}
                  className="flex items-center justify-between gap-3 py-2.5"
                >
                  <div className="flex min-w-0 items-baseline gap-3">
                    <span className="w-8 shrink-0 text-right text-xs tabular-nums text-[var(--olive)]">
                      {track.discNumber > 1
                        ? `${track.discNumber}.${track.trackNumber}`
                        : track.trackNumber}
                    </span>
                    <div className="min-w-0">
                      <Link
                        href={`/catalogo/canciones/${track.recordingMbid}`}
                        className="block truncate text-sm font-bold text-[var(--cream)] hover:text-[var(--clay)]"
                      >
                        {track.title}
                      </Link>
                      {track.artistName && track.artistName !== detail.artistName && (
                        <p className="truncate text-xs text-[var(--cream)]/65">
                          {track.artistName}
                        </p>
                      )}
                    </div>
                  </div>
                  <span className="shrink-0 text-xs tabular-nums text-[var(--cream)]/70">
                    {formatDuration(track.durationMs)}
                  </span>
                </li>
              ))}
            </ol>
          )}
        </section>

        <section className="space-y-3 border border-[var(--olive)] bg-[var(--forest)]/80 p-5 lg:col-span-5">
          <h2 className="text-xs font-bold uppercase tracking-widest text-[var(--clay)]">
            Ediciones concretas — releases ({detail.releases.length})
          </h2>
          {detail.releases.length === 0 ? (
            <p className="text-xs text-[var(--cream)]/60">
              No se encontraron ediciones individuales en este release-group.
            </p>
          ) : (
            <ul className="divide-y divide-[var(--olive)]/50">
              {detail.releases.map((rel) => {
                const isRep =
                  detail.representativeRelease?.releaseMbid === rel.releaseMbid;
                return (
                  <li key={rel.releaseMbid} className="space-y-1 py-3 text-xs">
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate font-bold text-[var(--cream)]">
                        {rel.title}
                      </span>
                      {isRep && (
                        <span className="shrink-0 border border-[var(--clay)] px-1.5 py-0.5 text-[10px] uppercase text-[var(--clay)]">
                          Representativa
                        </span>
                      )}
                    </div>
                    <p className="tabular-nums text-[var(--cream)]/75">
                      {[
                        rel.status,
                        rel.date,
                        rel.country,
                        rel.trackCount > 0 ? `${rel.trackCount} pistas` : null,
                      ]
                        .filter(Boolean)
                        .join(" · ") || "Edición"}
                    </p>
                    <p className="break-all text-[10px] text-[var(--olive)]">
                      release MBID: {rel.releaseMbid}
                    </p>
                  </li>
                );
              })}
            </ul>
          )}
        </section>
      </div>
    </div>
  );
}
