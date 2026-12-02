# Questions — Medium real-time dashboard (Trek, Dec 27 2024)

Ground truth: medium-realtime-dashboard-ts-websockets.md (visible text only — member-only past "timestamp: number…"). Kept OUT of the bench doc so neither arm sees the answer key.

1. What five features will the dashboard have?
   A: Connect to a WebSocket server for real-time updates; display data using different chart types (line, bar, and gauge charts); handle data updates smoothly with TypeScript types; implement error handling and reconnection logic; support multiple data streams.

2. What exact commands set up the project?
   A: mkdir realtime-dashboard; cd realtime-dashboard; npm init -y; npm install typescript @types/node --save-dev; npm install ws @types/ws chart.js; npx tsc --init.

3. What three technologies does the tutorial use to build the dashboard?
   A: TypeScript, WebSockets, and chart visualization (chart.js).

4. What fields does the MetricData interface define in the visible text?
   A: Only the start is visible — the interface opens with `timestamp: number` and the text cuts off there ("timestamp: number…"). No further fields are shown; anything beyond timestamp is not in the visible text.

5. Which packages are installed as dev dependencies, and which as regular dependencies?
   A: Dev (--save-dev): typescript, @types/node. Regular: ws, @types/ws, chart.js.
