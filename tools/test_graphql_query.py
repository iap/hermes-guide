#!/usr/bin/env python3
"""Regression tests for the review GraphQL query and its pagination wiring.

The old scratch probe built a query with ``.format()`` and a character-count
"Valid" check; it crashed on an unescaped brace and could print ``Valid`` while
the braces were unbalanced. ``tools/review_state.py`` already uses variables
and ``gh api graphql --paginate``. These tests lock that down: the query must
parse, its pagination cursor must be a variable (not interpolated text), and
the real ``fetch()`` path must pass ``--paginate`` and ``-F`` variables.

Test-only dependency: graphql-core.  CI installs it before running this file;
locally:  uv run --with graphql-core==3.2.6 python tools/test_graphql_query.py

Exit codes: 0 all checks pass, 1 at least one check failed, 2 dependency missing.
"""

from __future__ import annotations

import sys
from typing import Iterable

try:
    import graphql
except ImportError:
    print("FAIL: graphql-core is required (pip install graphql-core==3.2.6)")
    raise SystemExit(2)

import review_state


def iter_fields(node):
    """Yield every FieldNode in a document/selection/operation tree."""
    if isinstance(node, graphql.DocumentNode):
        for definition in node.definitions:
            yield from iter_fields(definition)
    elif isinstance(node, graphql.OperationDefinitionNode):
        yield from iter_fields(node.selection_set)
    elif isinstance(node, graphql.FieldNode):
        yield node
        if node.selection_set is not None:
            yield from iter_fields(node.selection_set)
    elif isinstance(node, graphql.SelectionSetNode):
        for selection in node.selections:
            yield from iter_fields(selection)
    elif isinstance(node, graphql.InlineFragmentNode):
        yield from iter_fields(node.selection_set)


def main() -> int:
    failures: list[str] = []
    checks = 0

    def check(condition: bool, message: str) -> None:
        nonlocal checks
        checks += 1
        if condition:
            print(f"ok: {message}")
        else:
            print(f"FAIL: {message}")
            failures.append(message)

    document = graphql.parse(review_state.THREADS_QUERY)
    operation = document.definitions[0]
    check(
        isinstance(operation, graphql.OperationDefinitionNode),
        "document has one operation definition",
    )

    variables = {v.variable.name.value: v.type for v in operation.variable_definitions}
    check(
        set(variables) == {"owner", "repo", "pr", "endCursor"},
        "query declares owner/repo/pr/endCursor variables",
    )
    query_text = review_state.THREADS_QUERY
    check("$owner: String!" in query_text and "$repo: String!" in query_text,
          "owner/repo are non-null variables")
    check("$pr: Int!" in query_text, "pr is a non-null variable")
    check("$endCursor: String)" in query_text,
          "endCursor is optional (null means first page)")

    fields = list(iter_fields(document))
    threads = next((f for f in fields if f.name.value == "reviewThreads"), None)
    check(threads is not None, "query contains the reviewThreads field")
    if threads is not None:
        args = {a.name.value: a for a in threads.arguments}
        check("first" in args, "reviewThreads requests a page size")
        check("after" in args, "reviewThreads accepts an after cursor")
        if "after" in args:
            check(
                isinstance(args["after"].value, graphql.VariableNode)
                and args["after"].value.name.value == "endCursor",
                "after uses the endCursor variable, not an interpolated string",
            )

    if threads is not None and getattr(threads, "selection_set", None) is not None:
        page_info = next(
            (
                f
                for f in threads.selection_set.selections
                if isinstance(f, graphql.FieldNode)
                and f.name.value == "pageInfo"
            ),
            None,
        )
    else:
        page_info = None
    check(page_info is not None, "query contains pageInfo on reviewThreads")
    if page_info is not None:
        page_fields = {
            f.name.value for f in iter_fields(page_info) if isinstance(f, graphql.FieldNode)
        }
        check("hasNextPage" in page_fields, "pageInfo exposes hasNextPage")
        check("endCursor" in page_fields, "pageInfo exposes endCursor")

    check("after: \"$" not in review_state.THREADS_QUERY,
          "query contains no raw after: string literal")
    check("c1" not in review_state.THREADS_QUERY,
          "query contains no hardcoded example cursor")

    # Exercise the real fetch path with a stubbed gh so no network is used.
    calls: list[list[str]] = []

    def fake_gh(args):
        calls.append(args)
        if args[:2] == ["pr", "view"]:
            return '{"headRefOid": "abc123", "mergeStateStatus": "CLEAN"}'
        if args[:2] == ["api", "graphql"]:
            return ""  # one empty page: no threads
        if args[:2] == ["api", "repos/iap/hermes-guide/pulls/448/reviews"]:
            return ""
        if args[:2] == ["api", "repos/iap/hermes-guide/issues/448/comments"]:
            return ""
        if args[:2] == ["api", "repos/iap/hermes-guide/commits/abc123/check-runs"]:
            return '{"check_runs": []}'
        if args[:2] == ["api", "repos/iap/hermes-guide/commits/abc123/statuses"]:
            return ""
        if args[:2] == ["api", "repos/iap/hermes-guide/commits/abc123"]:
            return "2026-01-01T00:00:00Z"
        return ""

    original_gh = review_state._gh
    review_state._gh = fake_gh
    try:
        data = review_state.fetch(448, "iap/hermes-guide")
    finally:
        review_state._gh = original_gh

    graphql_calls = [c for c in calls if c[:2] == ["api", "graphql"]]
    review_calls = [
        c for c in graphql_calls
        if f"query={review_state.THREADS_QUERY}" in c
    ]
    check(len(review_calls) == 1, "fetch makes the review-threads graphql call")
    if review_calls:
        graphql_args = review_calls[0]
        check("--paginate" in graphql_args,
              "graphql call uses --paginate for cursor pagination")
        flag_value_pairs = [
            (graphql_args[i], graphql_args[i + 1])
            for i in range(len(graphql_args) - 1)
            if graphql_args[i] in ("-f", "-F")
        ]

        def typed(flag: str, value: str) -> bool:
            return (flag, value) in flag_value_pairs

        def any_flag(flags: tuple[str, ...], value: str) -> bool:
            return any((flag, value) in flag_value_pairs for flag in flags)

        check(any_flag(("-f", "-F"), f"query={review_state.THREADS_QUERY}"),
              "graphql call passes the query constant")
        check(typed("-F", "owner=iap"),
              "graphql call passes owner as a typed variable (-F)")
        check(typed("-F", "repo=hermes-guide"),
              "graphql call passes repo as a typed variable (-F)")
        check(typed("-F", "pr=448"),
              "graphql call passes pr as a typed variable (-F)")
        check(data["head"] == "abc123", "fetch reads the head SHA")

    if failures:
        print(f"\n{len(failures)} check(s) failed")
        return 1
    print(f"\nOK: GraphQL query regression suite ({checks} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())