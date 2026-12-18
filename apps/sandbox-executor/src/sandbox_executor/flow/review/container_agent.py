from sandbox_executor.flow.context import FlowContext


def container_agent(context: FlowContext) -> str:
    # why: "inherit" maps to no runner image, so a dispatch without a resolved runner fails closed.
    return context.agent or "inherit"
