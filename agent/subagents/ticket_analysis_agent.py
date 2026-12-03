"""客诉分析子智能体：基于 service_tickets 表做非结构化客诉聚类与根因取证。"""

from agent.prompts import sub_agents_content
from agent.tool_observer import instrument_tool
from tools.ticket_tools import cluster_ticket_issues, query_service_tickets

ticket_analysis_agent = {
    "name": sub_agents_content["ticket"]["name"],
    "description": sub_agents_content["ticket"]["description"],
    "system_prompt": sub_agents_content["ticket"]["system_prompt"],
    "tools": [
        instrument_tool(query_service_tickets),
        instrument_tool(cluster_ticket_issues),
    ],
}
