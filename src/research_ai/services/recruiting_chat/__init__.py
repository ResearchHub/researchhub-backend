"""Scientist Finder: a chat that builds one ranked list of researchers.

``service.RecruitingChatService`` is the chat API's entry point,
``workflow.RecruitingWorkflow`` the turn setup the chat engine runs it with,
and ``list_service.RecruitingListService`` the list itself. After a filter
change, ``refill_service`` decides whether a background job (``refill_job``)
refills it. Kept free of imports so the engine's modules can import the list
tool names without a cycle.
"""
