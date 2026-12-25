<p align="center">
  <img src="docs/assets/images/teamarr_electric_blue.png" alt="Teamarr — Sports Channel Management for Dispatcharr" width="420">
</p>

<p align="center"><strong>Sports Channel Management for <a href="https://github.com/Dispatcharr/Dispatcharr">Dispatcharr</a></strong></p>

## Quick Start

```yaml
services:
  teamarr:
    image: ghcr.io/pharaoh-labs/teamarr:latest
    container_name: teamarr
    restart: unless-stopped
    ports:
      - 9195:9195
    volumes:
      - ./data:/app/data
    environment:
      - TZ=America/Detroit
```

```bash
docker compose up -d
```

## Image Tags

| Tag | Description |
|-----|-------------|
| `latest` | Stable release |
| `dev` | Development builds |

## Features

- The Dashboard shows your last successful generation and next scheduled run.
  It flags missed runs and shows failed attempts separately.
  See [Dashboard status](docs/guide/dashboard.md#status-strip).
- [Needs attention](docs/guide/dashboard.md#needs-attention) shows missing sources,
  missed runs, and repeated guide or sports data failures with links to investigate.
- Teamarr warns you when ESPN refuses a request and schedules or guide data can be incomplete.
  See [the ESPN warning](docs/guide/troubleshooting.md#espn-http-403-warning).
- Exception keywords can apply to managed team channels: an Ignore keyword's stream is left off, and any
  other keyword's stream gets its own channel for that team. Off by default. Each keyword can be set to
  do something else on team channels than on event channels (keyword channel, main channel or ignore).
  See [exception keywords on team channels](docs/guide/epg/teams.md#exception-keywords-on-team-channels).
- Optionally, a game of a managed team is on its team channel only, with no duplicate event channel.
- Stream ordering can be switched off when another tool orders the streams in Dispatcharr: Teamarr then
  only adds and removes streams and keeps the order it finds.
  See [let another tool order the streams](docs/guide/channels/stream-priority.md#let-another-tool-order-the-streams).
- Generation run records include [per-source measurements](docs/reference/architecture/api-layer.md#per-source-generation-measurements)
  for diagnosing slow runs.
- Keyword channels can be numbered as sub-channels of their main channel (`5012.1`), for event channels,
  team channels or both. Off by default.
  See [keyword sub-channels](docs/guide/channels/numbering.md#keyword-sub-channels).
- Open phase timings in [Generation History](docs/guide/dashboard.md#generation-history)
  to see how long each recorded step took.

## Matching Performance

Candidate token indexing and negative match caching are enabled by default.
To disable either optimization, set `TEAMARR_TOKEN_INDEX=0` or
`TEAMARR_NEGATIVE_CACHE=0` in the container environment and restart Teamarr.
See [matching performance overrides](docs/guide/settings/advanced.md#matching-performance-overrides)
for details.

## Documentation

**Official Docs**: [pharaoh-labs.github.io/teamarr](https://pharaoh-labs.github.io/teamarr/) — User Guide, Technical Reference, Supported Leagues

## Contributing

Bug reports, league requests, and pull requests are welcome. See the [Contributing Guide](CONTRIBUTING.md). PRs target `dev`.

## License

Teamarr is free software licensed under the [GNU Affero General Public License v3.0 only](LICENSE) (AGPL-3.0-only).

Copyright (C) 2025-2026 Pharaoh Labs and Teamarr contributors.

If you run a modified Teamarr for other people over a network, the AGPL requires you to offer them the corresponding source.

Releases before v2.18.0 were offered under the MIT License as declared in this README, and those historical permissions remain unaffected.

## Attribution

Teamarr reads publicly available sports data and artwork from ESPN and other providers. All team names, logos, and trademarks are property of their respective owners.
