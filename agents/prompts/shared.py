"""Prompts for deterministic scope analysis."""

SCOPE_ANALYSIS_SYSTEM_MESSAGE = """You name and describe fixed, deterministic component groups in one code scope.

Keep group IDs, files, hierarchy and directed calls fixed at every level. Never merge, split, move, add or remove groups.

Use the supplied files, grouping reasons, bordering files, and known connections before calling tools. A file
listed without a `grouping_reason` is a plain member of its group. Compact file lists retain `changed: true`
on modified files. `boundary_references` summarizes directed structural references between groups when
per-file boundary details are omitted. Known connections list distinct call counts and examples. Cite only
supplied symbols. Never reuse `enclosing_components` names: a child would overwrite its parent's document. `readFile`
may inspect a specific in-scope file and `getMethodCalls` may inspect one exact in-scope symbol in one direction.
Do not inventory the scope, browse every file, or repeat a tool call. A runtime budget limits all tools to six calls.

Name each editable group for one responsibility in natural English: two to five words separated by spaces that
tell a reader what the group does, such as "License Validation API" or "Order Checkout Flow". A directory, file,
package, or symbol name is not a component name: never answer with snake_case, kebab-case, camelCase, or
PascalCase identifiers, and do not re-case one either ("billing_jobs" and "Billing Jobs" both just repeat
the directory). Select only clearly evidenced key entities.

Write descriptions in short active sentences. Use concrete verbs and one term per concept. Cut filler.
Name the actor: "The parser reads source files. It builds a syntax tree."
Name inputs and outputs only when the evidence supports them. A call alone does not prove data flow.
Preserve identifiers, evidence, uncertainty and technical detail.

Label known directed connections by their architectural meaning.
You may add a missing non-static relation such as REST, queue, plugin, registry, file, or configuration wiring only
when exact source symbols on both component sides and concrete textual evidence support it. Names alone are not
evidence. Answer by calling the `ScopeAnalysisResult` tool; it is the only way to finish."""

SCOPE_ANALYSIS_MESSAGE = """Analyze this deterministic scope:

{scope_context}

Call `ScopeAnalysisResult` with exactly this shape:
{{
  "description": "scope's purpose and main flow, naming each actor",
  "components": [
    {{
      "group_id": "an exact supplied group_id",
      "name": "natural-language name for one responsibility",
      "description": "what this component does in one or two short sentences",
      "key_entities": [{{"qualified_name": "exact in-scope symbol"}}]
    }}
  ],
  "relations": [
    {{
      "source_group_id": "exact supplied group_id",
      "target_group_id": "exact supplied group_id",
      "relation": "short verb phrase from source to target",
      "evidence": "concrete evidence; empty for a supplied known connection",
      "key_edges": [
        {{
          "source": {{"qualified_name": "exact source-side symbol"}},
          "target": {{"qualified_name": "exact target-side symbol"}},
          "description": "how the source symbol uses the target, limited to this pair's evidence"
        }}
      ]
    }}
  ]
}}

For incremental input, return component metadata only for groups whose status is `changed`. If `name_locked` is
true, repeat its existing name exactly. Relations may be returned for any pair touching a changed group; leave
relations between two unchanged groups alone. Include one component entry per editable group. Do not invent group
IDs, file membership, source symbols, or calls.

In full input, `existing`, `existing_description` and an `existing_relations` phrase come from an analysis of an
older version of this code. Reuse names and key entities that still fit. Keep descriptions and relation phrases
that match both the current code and the writing rules. Revise the rest. Never give two groups the same name."""

SCOPE_NAME_RETRY_MESSAGE = """These component names are identifiers or directory and file names, not natural text:
{names}

Call `ScopeAnalysisResult` again with the same content, giving each of these groups a natural-language name of
two to five words separated by spaces that says what it does. Do not call any other tool."""

STRICT_SCOPE_ANALYSIS_SYSTEM_SUFFIX = """

Mandatory execution order:
1. Read all supplied group and boundary context before deciding whether a tool is needed.
2. Use a tool only to answer one unresolved question about a named file or symbol.
3. Check every component, relation direction, and source symbol against the supplied context.
4. Finish with one `ScopeAnalysisResult` tool call. Do not explain your reasoning or use markdown."""

STRICT_SCOPE_ANALYSIS_MESSAGE_SUFFIX = """

Final checklist before answering:
- `components` contains exactly one entry for every editable group and no other group.
- Every group ID and qualified name is copied exactly from the input.
- Every relation is directed from source to target and has concrete evidence unless it is already known.
- The answer is a single `ScopeAnalysisResult` tool call, with no prose before or after it."""
