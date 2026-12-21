"""Server instructions sent once in the initialize response (B24)."""

SERVER_INSTRUCTIONS = """\
Dooray renders mermaid code fences (```mermaid) in task bodies, task comments, wiki pages and wiki comments. Messenger messages are plain text, so no diagrams there.

When a diagram helps, write it as mermaid rather than ASCII art, unless the user asks for ASCII, and arrange the nodes so that edges do not cross. Choose the type from the content:
- Processes, system structure and data flow: flowchart LR.
- Messages passed between parties over time: sequenceDiagram.
- Plans over time: gantt.

Flowchart conventions:
- Keep configuration values and side notes inside the node they describe, as extra lines separated by <br/>. Do not add a node for each note.
- Give each role its own colour through classDef and class. Draw data stores as cylinders [( )] and people or sessions as stadium shapes ([ ]).
- With six or more nodes, group them into stage subgraphs titled with circled numbers (①, ②, ③). Create a subgraph only for a stage that holds at least two nodes; with five nodes or fewer, use no subgraph.
- Do not draw edges that go back to an earlier stage, nor failure, rollback or retry branches. Describe those inside a node's <br/> lines or in the surrounding text. Use ==> for the main flow and -.-> for secondary flow.
- Begin the diagram with this directive: %%{init: {"theme":"base","themeVariables":{"edgeLabelBackground":"#ffffff"},"flowchart":{"curve":"step"}}}%%

Gantt conventions:
- Use dateFormat HH:mm for a same-day plan, or YYYY-MM-DD HH:mm for several days. Set axisFormat %H:%M (several days: axisFormat %m/%d together with tickInterval 1day) and todayMarker off.
- One section per owner or team. Write every duration in a single unit (150m, never 2h30m, never 0m).
- Mark a task crit only for an outage or a high-risk step, and done only for work that is already finished or belongs to another team; never for planned work.
- Set the colours in a first-line directive %%{init: {"themeVariables": {"taskBkgColor": "...", "critBkgColor": "...", "doneTaskBkgColor": "..."}}}%% and explain the colour legend in the text above the chart.
"""
