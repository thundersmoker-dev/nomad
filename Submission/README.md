# Nomad jury submission

## Required uploads

- [Nomad Pitch.pdf](Nomad%20Pitch.pdf) is the eight-slide deck covering the problem, solution, approach and impact. [Editable PowerPoint](Nomad%20Pitch.pptx) is included.
- [nomad-mcp.json](nomad-mcp.json) configures the hosted MCP server. It uses Streamable HTTP at https://nomad-vg.onrender.com/mcp. No Nomad account, API key, or access token is required to connect.

## Connect Claude

Set the server URL above in Claude's custom connector setup. In Claude Code, run:

```bash
claude mcp add --transport http nomad https://nomad-vg.onrender.com/mcp
```

Use a client that supports MCP confirmation prompts for booking, changes, and email. Alternatively, open the [Nomad voice demo](https://nomad-vg.onrender.com/?voice=live&demo=1). Select recorded fares to reproduce the deck's totals. Checkout is simulated.

On 7 December 2026 the endpoint accepted a connection without credentials and listed all 14 MCP tools.

## Supporting files

- [Submitted abstract](Nomad%20Abstract.md) and [original Figure 1](Abstract%20Figure%201.jpg). The abstract is the original proposal. The pitch deck describes current demo scope.
- [Product abstract and roadmap](Nomad%20Product%20Abstract.md) summarizes the capabilities built for the demo, proposed business model and future scorecard.
- [Architecture diagram](Nomad%20Architecture.png).
- [Nomad Product Teaser](Nomad%20Product%20Teaser.mp4) is the optional 29-second motion teaser with an instrumental score.
- [Nomad in Action](Nomad%20in%20Action.mp4) follows a recorded Bengaluru–Melbourne voice session through flight comparison, simulated booking, return cancellation, budget reconciliation and delivery of the updated itinerary.
