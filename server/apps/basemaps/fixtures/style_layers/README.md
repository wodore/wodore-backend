# External basemap layer snapshots

Layer ids (in style order) of the basemaps whose style is an EXTERNAL
`style_url` — `ch-swisstopo-light`, `maptiler-hybrid`, `openfreemap-liberty`.
The seed cannot fetch those styles, so their slot `anchors` (one per slot,
`map_seed`) are verified against these snapshots in
`tests/apps/basemaps/test_map_slots.py`: an anchor naming a layer the live
style lacks is dropped by the client and that slot lands on top of the map
(the row carried two such dead ids for months before this check existed).

A snapshot proves nothing about the live style: upstream may rename or
reorder layers at any time (swisstopo ships a versioned `lightbasemap`).
When it does, re-record and re-pick the anchors:

```bash
# keyless styles — one JSON object per file, see the shape below
curl -s https://tiles.openfreemap.org/styles/liberty \
  | jq '{layer: "openfreemap-liberty",
         style_url: "https://tiles.openfreemap.org/styles/liberty",
         style_name: .name, recorded: (now | todate),
         layers: [.layers[] | {id, type}]}'
```

`maptiler-hybrid` needs the API key: take the resolved `style_url` from the
catalog entry (`GET /v1/map/layers/maptiler-hybrid`), fetch it, and record
the layers only — never a resolved URL (it carries the key).

Shape of one file:

```json
{
  "layer": "<basemap slug>",
  "style_url": "<the seed's style_url, {{env:…}} token unresolved>",
  "style_name": "<the style document's name, or null>",
  "recorded": "<YYYY-MM-DD>",
  "layers": [{"id": "…", "type": "background|fill|line|symbol|…"}]
}
```
