# Nomad jury submission

## Required files

- [Nomad Pitch.pdf](Nomad%20Pitch.pdf) is the eight-slide pitch deck covering the problem, solution, approach and impact. [Editable PowerPoint](Nomad%20Pitch.pptx) is included.
- [nomad-mcp.json](nomad-mcp.json) configures the hosted MCP server at `https://nomad-vg.onrender.com/mcp` using Streamable HTTP. No API key is required.
- [Nomad Abstract.md](Nomad%20Abstract.md) describes the project and technical approach.

## Connect Claude

In Claude Code, run:

```bash
claude mcp add --transport http nomad https://nomad-vg.onrender.com/mcp
```

The MCP endpoint completed an initialize handshake and returned its tool list over Streamable HTTP on 8 December 2026. Use a client that supports confirmation prompts for booking, changes and email. The [voice demo](https://nomad-vg.onrender.com/?voice=live&demo=1) is also available; checkout is simulated.

## Supporting files

- [Nomad Business One-Pager](Nomad%20Business%20One-Pager.png) presents the market opportunity, proposed hotel referral model and staged go-to-market plan.
- [Nomad Product Summary](<Nomad_ Product Summary.pdf>) explains the product capabilities and roadmap.
- [Nomad Architecture](Nomad%20Architecture.png) diagrams the server, agent, traveler and booking-integrity boundaries.
- [Nomad Product Teaser](Nomad%20Product%20Teaser.mp4) is the 29-second motion teaser.
- [Nomad in Action](Nomad%20in%20Action.mp4) shows a Bengaluru–Melbourne voice session through flight comparison, simulated booking, cancellation, budget reconciliation and itinerary email.

The business one-pager's market figures are from [VIDEC's *India Travel Market Opportunity Study FY22–FY27*](https://videc.co/wp-content/uploads/2025/04/Report%E2%80%94VIDECs-India-Travel-Market-Report-FY22-FY27_M.pdf) (April 2025, pp. 7 and 15). Its 0.01% share, average booking value, referral fee, volumes and milestones are planning scenarios, not achieved results or current revenue. Demo checkout is simulated.
