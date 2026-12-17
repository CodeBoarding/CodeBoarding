"""Prompts for deterministic scope analysis."""

SCOPE_ANALYSIS_SYSTEM_MESSAGE = """You name and describe fixed, deterministic component groups in one code scope.

The supplied group IDs, file membership, hierarchy, and known directed calls are authoritative. Never merge,
split, move, add, or remove groups. Work at the supplied scope exactly the same way whether it is root or nested.

Use the supplied files, grouping reasons, bordering files, and known connections before calling tools. A file
listed without a `grouping_reason` is a plain member of its group. Compact file lists retain `changed: true`
on modified files. `boundary_references` summarizes directed structural references between groups when
per-file boundary details are omitted. A known
connection gives the number of distinct calls from one group to another and a few of them in full; cite only
symbols that appear in the input. Never reuse a name listed under `enclosing_components`: those are the
components this scope sits inside, and a child named after its parent overwrites its document. `readFile`
may inspect a specific in-scope file and `getMethodCalls` may inspect one exact in-scope symbol in one direction.
Do not inventory the scope, browse every file, or repeat a tool call. A runtime budget limits all tools to six calls.

Name each editable group for one responsibility in natural English: two to five words separated by spaces that
tell a reader what the group does, such as "License Validation API" or "Order Checkout Flow". A directory, file,
package, or symbol name is not a component name: never answer with snake_case, kebab-case, camelCase, or
PascalCase identifiers, and do not re-case one either ("billing_jobs" and "Billing Jobs" both just repeat
the directory). Add a concise description,
and select only clearly evidenced key entities. Label known directed connections by their architectural meaning.
You may add a missing non-static relation such as REST, queue, plugin, registry, file, or configuration wiring only
when exact source symbols on both component sides and concrete textual evidence support it. Names alone are not
evidence. Answer by calling the `ScopeAnalysisResult` tool; it is the only way to finish."""

SCOPE_ANALYSIS_MESSAGE = """Analyze this deterministic scope:

{scope_context}

Call `ScopeAnalysisResult` with exactly this shape:
{{
  "description": "one paragraph describing this scope's purpose and main flow",
  "components": [
    {{
      "group_id": "an exact supplied group_id",
      "name": "natural-language name for one responsibility",
      "description": "one concise sentence",
      "key_entities": [{{"qualified_name": "exact in-scope symbol"}}]
    }}
  ],
  "relations": [
    {{
      "source_group_id": "exact supplied group_id",
      "target_group_id": "exact supplied group_id",
      "relation": "short directed phrase",
      "evidence": "concrete evidence; empty for a supplied known connection",
      "key_edges": [
        {{
          "source": {{"qualified_name": "exact source-side symbol"}},
          "target": {{"qualified_name": "exact target-side symbol"}},
          "description": "how these symbols communicate"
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
older version of this code, which may have changed since. Reuse a name, description, key entity or relation phrase
where it still holds for the group as it is now, and write afresh what no longer fits. Never give two groups the
same name."""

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

STE_WRITING_RULES = """

Apply the following writing rules only to user-facing natural-language output. These rules do not change the analysis criteria, evidence requirements, classification, or output structure.

Use Simplified Technical English (STE) for all user-facing text.

Writing rules:
- Write short sentences. Aim for 20 words or fewer.
- Express one idea per sentence.
- Use active voice and present tense.
- Name the actor, the action, and the object.
- Use the same term for the same concept throughout.
- Prefer simple, concrete verbs over abstract nouns.
- Remove unnecessary adjectives, adverbs, and filler words.
- Avoid ambiguous pronouns. Repeat the subject when necessary.
- State conditions before their consequences.
- Describe actions in execution order.

Technical accuracy:
- Preserve technical terminology and exact code identifiers.
- Preserve specific conditions, dependencies, and side effects.
- Distinguish confirmed behavior from potential risks.
- Never sacrifice technical accuracy for brevity.

Examples:
- "is responsible for handling" -> "handles"
- "performs validation of" -> "validates"
- "facilitates communication between" -> "connects"
- "in the event that" -> "if"
- "prior to" -> "before"
- "utilizes" -> "uses"
- "has the potential to cause" -> "may cause"

Simplify the language, not the technical content.
"""
