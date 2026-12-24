"""Talaria Focus: says in the chat that ordered the work when it needs you, and carries your answer back."""


def register(ctx):
    from . import answers, cli, core, turns
    focus = core.Focus(ctx)
    turn = turns.Turns(focus)
    ctx.register_hook("on_kanban_dispatch_tick", focus.tick)
    ctx.register_hook("pre_llm_call", turn.before)
    ctx.register_hook("pre_tool_call", turn.tool)
    ctx.register_hook("transform_llm_output", turn.after)
    ctx.register_hook("on_session_end", turn.end)
    ctx.register_middleware("llm_execution", turn.around)
    ctx.register_auxiliary_task(answers.TASK, display_name="Focus：判斷你在回答哪一題", description="只在有事情等你、而你回的是一整句話時用到。",
                                defaults={"timeout": 25, "reasoning_effort": "low"})
    ctx.register_cli_command("talaria-focus", "Talaria Focus: status, settings, removal", cli.arguments, lambda args: cli.run(focus, args))
    ctx.on_unload(focus.unload)
