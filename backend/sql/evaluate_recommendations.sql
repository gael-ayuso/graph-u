-- Aggregate only. The request cohort and its observations share [since, until).
WITH cohort AS MATERIALIZED (
    SELECT q.id, q."userId", CASE WHEN q."completedAt" >= %(until)s THEN 'PENDING' ELSE q.status END AS status,
           m.name, m.version,
           q.parameters #> '{response,blend,weights}' AS weights
    FROM app.recommendation_request q
    JOIN app.recommendation_model m ON m.id = q."modelId"
    JOIN app.users u ON u.id = q."userId" AND u."deletedAt" IS NULL
    WHERE q."createdAt" >= %(since)s AND q."createdAt" < %(until)s
), observed AS MATERIALIZED (
    SELECT r.id, r."requestId", r."recordingId", q."userId", r.rank,
           r.explanation ->> 'artistId' AS artist,
           actions.impressed_at, actions.playlist_save, actions.favorite_save, vote.value
    FROM cohort q
    JOIN app.recommendation_result r ON r."requestId" = q.id AND r."createdAt" < %(until)s
    CROSS JOIN LATERAL (
        SELECT min(e."createdAt") FILTER (WHERE e.type = 'IMPRESSION') AS impressed_at,
               bool_or(e.type = 'SAVE' AND e.metadata ->> 'source' = 'playlist') AS playlist_save,
               bool_or(e.type = 'SAVE' AND e.metadata ->> 'source' IS DISTINCT FROM 'playlist') AS favorite_save
        FROM app.recommendation_event e
        WHERE e."resultId" = r.id AND e."requestId" = q.id AND e."createdAt" < %(until)s
    ) actions
    LEFT JOIN LATERAL (
        SELECT e.metadata ->> 'value' AS value
        FROM app.recommendation_event e
        WHERE e."resultId" = r.id AND e."requestId" = q.id
          AND e.type = 'FEEDBACK' AND e."createdAt" < %(until)s
        ORDER BY e."createdAt" DESC, e.id DESC LIMIT 1
    ) vote ON true
), attributed AS (
    -- Credit a current favorite to its most recent prior impression in the cohort.
    SELECT DISTINCT ON (o."userId", o."recordingId") o.id
    FROM observed o
    JOIN app.user_favorite_recording f ON f."userId" = o."userId" AND f."recordingId" = o."recordingId"
    WHERE o.impressed_at <= f."createdAt"
      AND f."createdAt" < %(until)s
      AND f."createdAt" <= o.impressed_at + interval '7 days'
    ORDER BY o."userId", o."recordingId", o.impressed_at DESC, o.id DESC
), per_request AS (
    SELECT o."requestId", count(*) AS results, count(DISTINCT o.artist) AS artists,
           count(o.artist) AS results_with_artist,
           count(o.impressed_at) AS impressions,
           count(*) FILTER (WHERE o.impressed_at IS NOT NULL AND o.value = 'LIKE') AS likes,
           count(*) FILTER (WHERE o.impressed_at IS NOT NULL AND o.value = 'DISLIKE') AS dislikes,
           count(*) FILTER (WHERE o.value = 'LIKE') AS all_likes,
           count(*) FILTER (WHERE o.value = 'DISLIKE') AS all_dislikes,
           count(*) FILTER (WHERE o.favorite_save) AS favorite_actions,
           count(*) FILTER (WHERE o.playlist_save) AS playlist_actions,
           count(a.id) AS attributed_favorites
    FROM observed o
    LEFT JOIN attributed a ON a.id = o.id
    WHERE o.rank <= %(k)s
    GROUP BY o."requestId"
)
SELECT q.name AS model, q.version, q.weights, count(*) AS requests,
       count(DISTINCT q."userId") AS accounts,
       count(*) FILTER (WHERE q.status = 'FAILED') AS failed,
       count(*) FILTER (WHERE q.status = 'PENDING') AS pending,
       count(*) FILTER (WHERE q.status = 'INSUFFICIENT_DATA') AS insufficient_data,
       count(p.results) AS requests_with_results,
       coalesce(sum(p.results), 0)::bigint AS results,
       avg(p.artists::float / nullif(p.results_with_artist, 0)) AS distinct_artist_ratio,
       coalesce(sum(p.impressions), 0)::bigint AS impressions,
       coalesce(sum(p.likes), 0)::bigint AS likes_on_impressions,
       coalesce(sum(p.dislikes), 0)::bigint AS dislikes_on_impressions,
       coalesce(sum(p.all_likes), 0)::bigint AS likes,
       coalesce(sum(p.all_dislikes), 0)::bigint AS dislikes,
       coalesce(sum(p.favorite_actions), 0)::bigint AS favorite_actions,
       coalesce(sum(p.playlist_actions), 0)::bigint AS playlist_actions,
       coalesce(sum(p.attributed_favorites), 0)::bigint AS attributed_favorites
FROM cohort q
LEFT JOIN per_request p ON p."requestId" = q.id
GROUP BY q.name, q.version, q.weights
ORDER BY q.name, q.version, q.weights;
