"""Source-derived proof context and heuristic theorem retrieval."""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import pairwise

from tla_mcp.domain import Diagnostic, Edge, EdgeKind, ProofStep, Provenance, QueryPage, Severity, Symbol, SymbolKind
from tla_mcp.queries import (
    QueryReader,
    QueryStore,
    _bound,
    _context_ids,
    _fingerprint,
    _match_diagnostics,
    _offset,
    _page,
)

# Preserve strings and symbolic operators, ignore line and nested block comments.
_TOKEN = re.compile(r'\(\*|\*\)|\\\*[^\n]*|"(?:\\.|[^"\\])*"|<\d+>[\w.]*|'
                    r'[A-Za-z_][A-Za-z_0-9]*(?:\s*!\s*[A-Za-z_][A-Za-z_0-9]*)*|'
                    r'\d+|\\[A-Za-z]+|/\\|\\/|==|=>|<=>|<=|>=|/=|\S')
_IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z_0-9]*')
_COMMENT_DELIMITER = re.compile(r'\(\*|\*\)')


def _tokens(text: str) -> list[re.Match[str]]:
    result = []
    offset = 0
    while match := _TOKEN.search(text, offset):
        offset = match.end()
        token = match.group()
        if token == '(*':
            depth = 1
            while depth and (delimiter := _COMMENT_DELIMITER.search(text, offset)):
                offset = delimiter.end()
                depth += 1 if delimiter.group() == '(*' else -1
            if depth:
                break
        elif not token.startswith(r'\*'):
            result.append(match)
    return result


def _formula(text: str, *, declaration: bool = False) -> str:
    tokens = _tokens(text)
    if not tokens:
        return ''
    start = 0
    if declaration and tokens[0].group() in {'THEOREM', 'LEMMA', 'COROLLARY', 'PROPOSITION'}:
        start = 1
        if len(tokens) > 2 and tokens[2].group() == '==':
            start = 3
    elif declaration and tokens[0].group().startswith('<') and tokens[0].group().endswith('.'):
        start = 1
    if start >= len(tokens):
        return ''
    end = next((match.start() for match in tokens[start:] if match.group() in {
        'PROOF', 'BY', 'OBVIOUS', 'OMITTED',
    } or (re.fullmatch(r'<\d+>[\w.]*\.', match.group())
          and not text[text.rfind('\n', 0, match.start()) + 1:match.start()].strip())), len(text))
    return text[tokens[start].start():end].strip()


def _assume_clause(formula: str) -> str | None:
    tokens = _tokens(formula)
    if not tokens or tokens[0].group() != 'ASSUME':
        return None
    # Nested ASSUME/PROVE clauses can occur in an outer hypothesis. Match the
    # corresponding PROVE token, retaining the authored hypothesis text.
    depth = 0
    for token in tokens:
        if token.group() == 'ASSUME':
            depth += 1
        elif token.group() == 'PROVE':
            depth -= 1
            if depth == 0:
                return formula[tokens[0].end():token.start()].strip()
    return None


def _step_statement(root: Symbol, step: ProofStep) -> str | None:
    span, origin = step.span, root.span
    if span is None or origin is None or span.path != origin.path or not root.statement:
        return None
    if not origin.start_line <= span.start_line <= span.end_line <= origin.end_line:
        return None
    lines = root.statement.splitlines()
    first, last = span.start_line - origin.start_line, span.end_line - origin.start_line
    if last >= len(lines):
        return None
    start = span.start_column - (origin.start_column if first == 0 else 1)
    end = span.end_column - (origin.start_column if last == 0 else 1)
    if first == last:
        return lines[first][start:end]
    return '\n'.join([lines[first][start:], *lines[first + 1:last], lines[last][:end]])


@dataclass(frozen=True)
class ProofContextItem:
    role: str
    symbol: Symbol
    provenance: Provenance = Provenance.RESOLVED
    text: str | None = None
    edge: Edge | None = None
    by_only: bool | None = None


@dataclass(frozen=True)
class LemmaCandidate:
    symbol: Symbol
    score: float
    match_reasons: tuple[str, ...]
    provenance: Provenance = Provenance.HEURISTIC


class ProofQueries:
    def __init__(self, store: QueryStore):
        self.store = store

    def context(self, snapshot_id: str, target: str, context_id: str | None = None, *,
                limit: int = 50, cursor: str | None = None) -> QueryPage:
        _bound(limit, 200, 'limit')
        if not target.strip():
            raise ValueError('Target must not be empty')
        with self.store.open_query(snapshot_id) as reader:
            contexts = _context_ids(reader, context_id)
            fingerprint = _fingerprint(snapshot_id, reader, 'proof_context', target, context_id, limit)
            offset = _offset(cursor, fingerprint)
            matches = reader.lookup(target, context_id)
            if len(matches) != 1:
                return _page(snapshot_id, reader, contexts, matches[offset:], limit, offset, fingerprint,
                             _match_diagnostics(matches))
            symbol, = matches
            if symbol.kind not in (SymbolKind.THEOREM, SymbolKind.PROOF_STEP) or symbol.context_id is None:
                diagnostic = Diagnostic('not_proof_target', Severity.INFO, 'Select a theorem or proof step.')
                return _page(snapshot_id, reader, contexts, (), limit, offset, fingerprint, (diagnostic,))
            items, diagnostics = _proof_items(reader, symbol)
            return _page(snapshot_id, reader, (symbol.context_id,), items[offset:], limit, offset,
                         fingerprint, diagnostics)

    def find_lemmas(self, snapshot_id: str, goal: str, context_id: str | None = None,
                    limit: int = 50, cursor: str | None = None) -> QueryPage[LemmaCandidate]:
        _bound(limit, 200, 'limit')
        tokens = _features(_formula(goal))
        if not tokens:
            raise ValueError('Goal must contain formula or search text')
        with self.store.open_query(snapshot_id) as reader:
            contexts = _context_ids(reader, context_id)
            fingerprint = _fingerprint(snapshot_id, reader, 'find_lemmas', goal, context_id, limit)
            offset = _offset(cursor, fingerprint)
            candidates = []
            for symbol, operators, fts_match in reader.lemma_candidates(goal, context_id):
                formula = _features(_formula(symbol.statement or '', declaration=True))
                if candidate := _rank(symbol, tokens, formula, operators, fts_match):
                    candidates.append(candidate)
            candidates.sort(key=lambda c: (-c.score, c.symbol.qualified_name, c.symbol.context_id, c.symbol.id))
            diagnostic = Diagnostic('heuristic_lemma_candidates', Severity.INFO,
                                    'Similarity ranks candidates; applicability and proof validity are unknown.')
            return _page(snapshot_id, reader, contexts, tuple(candidates[offset:]), limit, offset, fingerprint,
                         (diagnostic,))


def _proof_items(reader: QueryReader, target: Symbol) -> tuple[tuple[ProofContextItem, ...], tuple[Diagnostic, ...]]:
    context = target.context_id
    outlines = {outline.theorem_sid: outline for outline in reader.proof_outlines(context)}
    parents = {step.symbol_id: (owner, step) for owner, outline in outlines.items()
               for step in outline.steps if step.symbol_id is not None}
    chain = [target.id]
    while chain[-1] in parents and parents[chain[-1]][0] not in chain:
        chain.append(parents[chain[-1]][0])
    children = outlines[target.id].steps if target.id in outlines else ()
    previous = []
    for child, owner in pairwise(chain):
        for step in outlines[owner].steps:
            if step.symbol_id == child:
                break
            if step.symbol_id and not step.is_qed:
                previous.append(step.symbol_id)
    edges = tuple(edge for edge in reader.adjacent(context, target.id, 'forward')
                  if edge.kind in (EdgeKind.CITES, EdgeKind.EXPANDS))
    identities = set(chain) | set(previous) | {step.symbol_id for step in children if step.symbol_id}
    identities.update(edge.target_id for edge in edges)
    symbols = reader.symbols(context, identities)
    root = symbols.get(chain[-1], target)

    def formula(identity: str) -> str:
        symbol = symbols[identity]
        if identity in parents:
            source = _step_statement(root, parents[identity][1])
            if source:
                return _formula(source, declaration=True)
        return _formula(symbol.statement or '', declaration=True)

    outline = outlines.get(target.id)
    by_only = outline.root_by_only if outline else parents[target.id][1].by_only if target.id in parents else None
    items = [ProofContextItem('target', target, text=formula(target.id) or None, by_only=by_only)]
    for index, identity in enumerate(chain[1:]):
        if identity in symbols:
            items.append(ProofContextItem('parent' if index == 0 else 'ancestor', symbols[identity],
                                          text=formula(identity) or None))
    for identity in reversed(chain):
        if identity in symbols and (hypothesis := _assume_clause(formula(identity))):
            items.append(ProofContextItem('theorem_hypothesis', symbols[identity], Provenance.CONSERVATIVE, hypothesis))
    for assumption in reader.module_assumptions(root):
        items.append(ProofContextItem('visible_hypothesis', assumption, Provenance.CONSERVATIVE,
                                      assumption.statement))
    for identity in previous:
        if identity in symbols:
            # Prior siblings are candidates for source visibility. Their
            # availability depends on proof syntax, USE/HIDE and BY ONLY.
            items.append(ProofContextItem('visible_hypothesis', symbols[identity], Provenance.CONSERVATIVE,
                                          formula(identity) or None))
    for edge in edges:
        if edge.target_id in symbols:
            role = 'citation' if edge.kind == EdgeKind.CITES else 'definition_expansion'
            items.append(ProofContextItem(role, symbols[edge.target_id], edge.provenance, edge=edge))
    for child in children:
        if child.symbol_id in symbols:
            items.append(ProofContextItem('child', symbols[child.symbol_id], text=formula(child.symbol_id) or None))
    diagnostics = (
        Diagnostic('obligation_hypotheses_unavailable', Severity.INFO,
                   'Actual obligation hypotheses are unavailable until a TLAPM run supplies them.'),
        Diagnostic('source_proof_context', Severity.INFO,
                   'Source hypotheses and preceding steps are conservative visibility candidates; '
                   'USE/HIDE, BY ONLY and proof rules can change the actual obligation context. '
                   'Imported assumptions and other implicit facts may be missing.'),
    )
    if target.id not in outlines and target.id not in parents:
        diagnostics += (Diagnostic('proof_outline_unavailable', Severity.WARNING, 'No proof outline was indexed.'),)
    return tuple(items), diagnostics


def _features(formula: str) -> tuple[str, ...]:
    tokens = tuple(re.sub(r'\s*!\s*', '!', match.group()) if _IDENTIFIER.match(match.group()) else match.group()
                   for match in _tokens(formula))
    # Normalize only a simple outer single binder. Retain free names and the
    # domain expression. Do not guess at nested binders or shadowing.
    if (len(tokens) >= 4 and tokens[0] in (r'\A', r'\E') and _IDENTIFIER.fullmatch(tokens[1])
            and ':' in tokens[2:] and tokens[2] in (':', r'\in')):
        colon = tokens.index(':', 2)
        domain, body = tokens[2:colon], tokens[colon + 1:]
        if ',' not in domain and not set(body + domain) & {r'\A', r'\E', 'CHOOSE', 'LET', 'LAMBDA', '{', '[', '.'}:
            name = tokens[1]
            return (tokens[0], '$bound', *domain, ':', *('$bound' if t == name else t for t in body))
    return tokens


def _rank(symbol: Symbol, goal: tuple[str, ...], formula: tuple[str, ...], operators: set[str],
          fts_match: bool) -> LemmaCandidate | None:
    reasons = []
    score = 0.0
    if formula and goal == formula:
        reasons.append('normalized_formula')
        score += 8
    operators = operators & set(formula)
    shared_ops = operators & set(goal)
    if shared_ops:
        reasons.append('exact_operators')
        score += 4 * len(shared_ops) / len(operators)
    shared = set(goal) & set(formula)
    if shared:
        reasons.append('formula_tokens')
        score += 3 * len(shared) / len(set(goal) | set(formula))
    if fts_match:
        reasons.append('fts_text')
        score += 1
    if reasons:
        return LemmaCandidate(symbol, round(score, 6), tuple(reasons))
    return None
