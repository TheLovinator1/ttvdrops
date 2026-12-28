# TTVDrops

Track limited-time free rewards across Twitch, Kick, and Chzzk.

Streaming platforms give away free in-game items, channel perks, and other rewards
(called "drops") to viewers who meet conditions such as watching a streamer for a set
amount of time or subscribing to a participating channel. These offers are grouped into
"drop campaigns": collections of rewards distributed during a set period, each with its
own start and end dates and requirements. Campaigns are only available for a limited
window and are scattered across platforms, so they are easy to miss.

[ttvdrops.org](https://ttvdrops.org) monitors campaigns across
Twitch, Kick, and Chzzk, archives their data for historical reference, and publishes
RSS/Atom feeds. Historical campaign data is available as
[open datasets](https://ttvdrops.org/datasets/) under CC0.

## Features

- **Multi-platform**: Twitch, Kick, and Chzzk
- **RSS/Atom feeds**: Subscribe to campaigns, games, organizations, and rewards
- **MCP server**: Search drops, rewards, games, organizations, and dates from AI clients at `/mcp`
- **Historical archive**: Past campaigns remain searchable and downloadable
- **Search and browse**: Find campaigns by game, organization, channel, or reward
- **Open data**: All data is freely available under CC0
- **Installable app**: Install the site as a progressive web app from your browser

## MCP server

The site exposes an [MCP](https://modelcontextprotocol.io/) server at
`https://ttvdrops.org/mcp` for AI clients. It is read-only and requires no
authentication. Documentation is at
[`/docs/mcp/`](https://ttvdrops.org/docs/mcp/), and the server card is at
`/.well-known/mcp/server-card.json`.

Available tools:

- `search_drops`: Search campaigns by text, platform, status, game, organization, and date.
- `list_drops_between_dates`: List campaigns running during an inclusive date range.
- `get_drop`: Get a campaign's rewards, watch requirements, channels, and links.
- `search_games`: Find Twitch games and Kick categories with campaign counts.
- `search_organizations`: Find Twitch and Kick organizations with campaign counts.
- `get_stats`: Get campaign counts by platform and status.

Add it to an MCP client configuration as a Streamable HTTP server:

```json
{
  "mcpServers": {
    "ttvdrops": {
      "type": "http",
      "url": "https://ttvdrops.org/mcp"
    }
  }
}
```

## Running it yourself

Development setup, Docker deployment, host installation, and management commands are
documented in [CONTRIBUTING.md](CONTRIBUTING.md).

## Similar projects

Other sites that track Twitch drops:

- [twitchdrops.app](https://twitchdrops.app/)
- [Fenrisapps Twitch Drops](https://twitch-drops.fenrisapps.com/)
- [twitch-drops-api](https://github.com/SunkwiBOT/twitch-drops-api) (the API that powers some of these tools)
- [Drop Hunter](https://drophunter.app/?src=ttvdrops.org)
- [BadgeEmoteHQ](https://badgeemotehq.hipdiscovery.com/twitch)
- [Drop Lookout](https://www.botscabin.com/drop-lookout)
- [DropScope](https://www.dropscope.games/)
- [ttv-alerts](https://ttv-alerts.com/)
- [kick-alerts](https://kick-alerts.com/)

## Links

- **Website**: [ttvdrops.org](https://ttvdrops.org)
- **Images**: [ttvdrops.org/media/](https://ttvdrops.org/media/)
- **Donate**: [github.com/sponsors/TheLovinator1](https://github.com/sponsors/TheLovinator1)
- **Email**: [tlovinator@gmail.com](mailto:tlovinator@gmail.com)
- **Discord**: [TheLovinator](https://discord.com/users/126462229892694018)

## License

The source code is MIT licensed. Collected data is released under CC0.
