export type CatalogSearchEntityType = "recording" | "artist" | "album";

export type CatalogSource = "local_db" | "public_api";

export interface CatalogTag {
  name: string;
  count: number;
}

export interface CatalogArtistCredit {
  artistMbid: string;
  name: string;
  joinPhrase: string;
}

export interface CatalogPagination {
  limit: number;
  offset: number;
  count: number;
  hasMore: boolean;
  nextOffset: number | null;
}

export interface CatalogRecordingSummary {
  entityType: "recording";
  recordingMbid: string;
  title: string;
  artistName: string;
  artistMbid: string | null;
  durationMs: number | null;
  comment: string | null;
  releaseTitle: string | null;
  releaseMbid: string | null;
  releaseGroupMbid: string | null;
  coverReleaseMbid: string | null;
  coverReleaseGroupMbid: string | null;
  coverUrl: string | null;
}

export interface CatalogArtistSummary {
  entityType: "artist";
  artistMbid: string;
  name: string;
  sortName: string | null;
  type: string | null;
  country: string | null;
  area: string | null;
  beginYear: number | null;
  endYear: number | null;
  ended: boolean;
  comment: string | null;
  coverReleaseMbid: string | null;
  coverReleaseGroupMbid: string | null;
  coverUrl: string | null;
}

/**
 * Álbum canónico en MusicBrainz (`release-group`).
 * Las ediciones físicas/digitales concretas se modelan como `release` (`releaseMbid`).
 */
export interface CatalogAlbumSummary {
  entityType: "release-group";
  releaseGroupMbid: string;
  title: string;
  artistName: string;
  artistMbid: string | null;
  primaryType: string | null;
  secondaryTypes: string[];
  firstReleaseDate: string | null;
  comment: string | null;
  representativeReleaseMbid: string | null;
  coverReleaseMbid: string | null;
  coverReleaseGroupMbid: string | null;
  coverUrl: string | null;
}

export interface CatalogRecordingRelease {
  releaseMbid: string;
  releaseGroupMbid: string;
  title: string;
  releaseGroupTitle: string;
  primaryType: string | null;
  status: string | null;
  date: string | null;
}

export interface CatalogRecordingDetail {
  entityType: "recording";
  recordingMbid: string;
  title: string;
  artistName: string;
  artistMbid: string | null;
  artists: CatalogArtistCredit[];
  durationMs: number | null;
  comment: string | null;
  isrc: string[];
  tags: CatalogTag[];
  releases: CatalogRecordingRelease[];
  coverReleaseMbid: string | null;
  coverReleaseGroupMbid: string | null;
  coverUrl: string | null;
  source: CatalogSource;
}

export interface CatalogArtistRelation {
  type: string;
  direction: string;
  targetType: "artist";
  targetMbid: string;
  targetName: string;
}

export interface CatalogArtistDetail {
  entityType: "artist";
  artistMbid: string;
  name: string;
  sortName: string | null;
  type: string | null;
  country: string | null;
  area: string | null;
  beginYear: number | null;
  endYear: number | null;
  ended: boolean;
  comment: string | null;
  tags: CatalogTag[];
  albums: CatalogAlbumSummary[];
  topRecordings: CatalogRecordingSummary[];
  relations: CatalogArtistRelation[];
  coverReleaseMbid: string | null;
  coverReleaseGroupMbid: string | null;
  coverUrl: string | null;
  source: CatalogSource;
}

export interface CatalogAlbumRelease {
  releaseMbid: string;
  title: string;
  status: string | null;
  date: string | null;
  country: string | null;
  trackCount: number;
  comment: string | null;
}

export interface CatalogAlbumTrack {
  recordingMbid: string;
  title: string;
  artistName: string;
  artistMbid: string | null;
  durationMs: number | null;
  discNumber: number;
  position: number;
  trackNumber: string;
}

export interface CatalogAlbumDetail {
  entityType: "release-group";
  releaseGroupMbid: string;
  title: string;
  artistName: string;
  artistMbid: string | null;
  artists: CatalogArtistCredit[];
  primaryType: string | null;
  secondaryTypes: string[];
  firstReleaseDate: string | null;
  comment: string | null;
  tags: CatalogTag[];
  representativeRelease: CatalogAlbumRelease | null;
  releases: CatalogAlbumRelease[];
  tracks: CatalogAlbumTrack[];
  coverReleaseMbid: string | null;
  coverReleaseGroupMbid: string | null;
  coverUrl: string | null;
  source: CatalogSource;
}

export type CatalogSearchItem =
  | CatalogRecordingSummary
  | CatalogArtistSummary
  | CatalogAlbumSummary;

export interface CatalogSearchResponse<T extends CatalogSearchItem = CatalogSearchItem> {
  type: CatalogSearchEntityType;
  query: {
    q: string;
    artist: string;
  };
  pagination: CatalogPagination;
  source: CatalogSource;
  items: T[];
}
