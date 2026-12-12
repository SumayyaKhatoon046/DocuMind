"""Conservative PostgreSQL-aware safety classifier for migration SQL.

This is deliberately a *lexer*, not a full SQL parser. It tokenizes just enough
PostgreSQL lexical structure to split a migration into statements and to inspect the
leading keywords of each statement while ignoring:

* line comments (``--``) and nested block comments (``/* ... */``);
* single-quoted strings, including ``E'...'`` escape strings and ``''`` escapes;
* double-quoted identifiers, including ``""`` escapes;
* dollar-quoted strings (``$$...$$`` and ``$tag$...$tag$``);
* quoted identifiers and literals that merely contain SQL keywords.

The policy is fail-closed and allow-list based. A migration may contain only:

* ``CREATE TABLE ...`` (optionally ``IF NOT EXISTS``);
* ``CREATE INDEX ...`` / ``CREATE UNIQUE INDEX ...``
  (optionally ``CONCURRENTLY`` and ``IF NOT EXISTS``).

Every other statement is rejected, including ``DROP``/``ALTER``/``TRUNCATE``,
``INSERT``/``UPDATE``/``DELETE``, ``DO`` blocks, transaction control, ``SELECT``,
``SET``/``CALL``/``EXECUTE``, and unknown or malformed statements. Comments,
whitespace, casing and statement splitting cannot change the decision.
"""

from dataclasses import dataclass

# Token kinds. Only ``word`` tokens can carry a SQL keyword; quoted identifiers,
# strings, dollar-quoted bodies and parameters are never treated as keywords.
WORD = "word"
QUOTED = "quoted"
STRING = "string"
DOLLAR = "dollar"
NUMBER = "number"
PARAM = "param"
PUNCT = "punct"


class UnsafeSqlError(Exception):
    """A migration contains SQL outside the approved safety policy."""


@dataclass(frozen=True)
class Token:
    kind: str
    text: str = ""


@dataclass(frozen=True)
class Statement:
    tokens: tuple[Token, ...]


def _is_ident_start(ch: str) -> bool:
    return ch == "_" or ch.isalpha() or ord(ch) >= 128


def _is_ident_cont(ch: str) -> bool:
    return ch == "_" or ch == "$" or ch.isalnum() or ord(ch) >= 128


def _is_dollar_tag_cont(ch: str) -> bool:
    # A dollar-quote tag follows unquoted-identifier rules but may not contain ``$``.
    return ch == "_" or ch.isalnum() or ord(ch) >= 128


def _skip_block_comment(sql: str, start: int) -> int:
    """Return the index just past a (possibly nested) block comment."""
    length = len(sql)
    depth = 1
    index = start + 2
    while index < length:
        if sql.startswith("/*", index):
            depth += 1
            index += 2
        elif sql.startswith("*/", index):
            depth -= 1
            index += 2
            if depth == 0:
                return index
        else:
            index += 1
    raise UnsafeSqlError("unterminated block comment")


def _lex_single_quoted(sql: str, quote: int, *, backslash_escapes: bool) -> int:
    """Return the index just past a single-quoted string starting at ``quote``."""
    length = len(sql)
    index = quote + 1
    while index < length:
        ch = sql[index]
        if backslash_escapes and ch == "\\":
            # E'...' strings honour backslash escapes, including \'.
            index += 2
            continue
        if ch == "'":
            if index + 1 < length and sql[index + 1] == "'":
                index += 2  # '' is an escaped quote
                continue
            return index + 1
        index += 1
    raise UnsafeSqlError("unterminated single-quoted string")


def _lex_double_quoted(sql: str, quote: int) -> int:
    """Return the index just past a quoted identifier starting at ``quote``."""
    length = len(sql)
    index = quote + 1
    while index < length:
        if sql[index] == '"':
            if index + 1 < length and sql[index + 1] == '"':
                index += 2  # "" is an escaped quote
                continue
            return index + 1
        index += 1
    raise UnsafeSqlError("unterminated quoted identifier")


def _dollar_quote_end(sql: str, start: int) -> int | None:
    """Return the end of a dollar-quoted string, or ``None`` if this is not one."""
    length = len(sql)
    index = start + 1
    if index >= length:
        return None
    if sql[index] == "$":
        tag = ""
        body_start = index + 1
    else:
        if not _is_ident_start(sql[index]):
            return None
        index += 1
        while index < length and _is_dollar_tag_cont(sql[index]):
            index += 1
        if index >= length or sql[index] != "$":
            return None
        tag = sql[start + 1 : index]
        body_start = index + 1

    closing = f"${tag}$"
    end = sql.find(closing, body_start)
    if end == -1:
        raise UnsafeSqlError("unterminated dollar-quoted string")
    return end + len(closing)


def _scan_number(sql: str, start: int) -> int:
    length = len(sql)
    index = start + 1
    while index < length and (sql[index].isdigit() or sql[index] in "._"):
        index += 1
    # Consume a signed exponent without treating a following identifier as numeric.
    if index < length and sql[index] in "eE":
        probe = index + 1
        if probe < length and sql[probe] in "+-":
            probe += 1
        if probe < length and sql[probe].isdigit():
            index = probe
            while index < length and sql[index].isdigit():
                index += 1
    return index


def split_statements(sql: str) -> list[Statement]:
    """Split ``sql`` on top-level semicolons, ignoring quoted/comment content.

    Unterminated strings, quoted identifiers, dollar quotes and block comments raise
    :class:`UnsafeSqlError` (fail closed). Empty/comment-only statements are ignored.
    """
    statements: list[Statement] = []
    tokens: list[Token] = []
    length = len(sql)
    index = 0

    while index < length:
        ch = sql[index]

        if ch in " \t\r\n\f\v":
            index += 1
            continue

        if ch == "-" and index + 1 < length and sql[index + 1] == "-":
            index += 2
            while index < length and sql[index] not in "\r\n":
                index += 1
            continue

        if ch == "/" and index + 1 < length and sql[index + 1] == "*":
            index = _skip_block_comment(sql, index)
            continue

        # U&'...' and U&"..." are checked before the generic U identifier.
        if (
            ch in "Uu"
            and index + 2 < length
            and sql[index + 1] == "&"
            and sql[index + 2] in "'\""
        ):
            if sql[index + 2] == "'":
                index = _lex_single_quoted(sql, index + 2, backslash_escapes=False)
                tokens.append(Token(STRING))
            else:
                index = _lex_double_quoted(sql, index + 2)
                tokens.append(Token(QUOTED))
            continue

        # E'...' escape strings; B/X/N string prefixes are plain quoted strings here.
        if ch in "Ee" and index + 1 < length and sql[index + 1] == "'":
            index = _lex_single_quoted(sql, index + 1, backslash_escapes=True)
            tokens.append(Token(STRING))
            continue
        if ch in "BbXxNn" and index + 1 < length and sql[index + 1] == "'":
            index = _lex_single_quoted(sql, index + 1, backslash_escapes=False)
            tokens.append(Token(STRING))
            continue

        if ch == "'":
            index = _lex_single_quoted(sql, index, backslash_escapes=False)
            tokens.append(Token(STRING))
            continue

        if ch == '"':
            index = _lex_double_quoted(sql, index)
            tokens.append(Token(QUOTED))
            continue

        if ch == "$":
            end = _dollar_quote_end(sql, index)
            if end is not None:
                tokens.append(Token(DOLLAR))
                index = end
                continue
            if index + 1 < length and sql[index + 1].isdigit():
                index += 1
                while index < length and sql[index].isdigit():
                    index += 1
                tokens.append(Token(PARAM))
                continue
            tokens.append(Token(PUNCT, ch))
            index += 1
            continue

        if _is_ident_start(ch):
            end = index + 1
            while end < length and _is_ident_cont(sql[end]):
                end += 1
            tokens.append(Token(WORD, sql[index:end]))
            index = end
            continue

        if ch.isdigit():
            end = _scan_number(sql, index)
            tokens.append(Token(NUMBER, sql[index:end]))
            index = end
            continue

        if ch == ";":
            if tokens:
                statements.append(Statement(tuple(tokens)))
                tokens = []
            index += 1
            continue

        tokens.append(Token(PUNCT, ch))
        index += 1

    if tokens:
        statements.append(Statement(tuple(tokens)))
    return statements


def _is_word(token: Token, value: str) -> bool:
    return token.kind == WORD and token.text.upper() == value


def _consume_if_not_exists(tokens: tuple[Token, ...], index: int) -> int:
    if (
        index + 2 < len(tokens)
        and _is_word(tokens[index], "IF")
        and _is_word(tokens[index + 1], "NOT")
        and _is_word(tokens[index + 2], "EXISTS")
    ):
        return index + 3
    return index


def _has_name(tokens: tuple[Token, ...], index: int) -> bool:
    return index < len(tokens) and tokens[index].kind in {WORD, QUOTED}


def _classify_index(tokens: tuple[Token, ...], index: int, label: str) -> str:
    if index < len(tokens) and _is_word(tokens[index], "CONCURRENTLY"):
        index += 1
    index = _consume_if_not_exists(tokens, index)
    if not _has_name(tokens, index):
        raise UnsafeSqlError("CREATE INDEX is missing a name")
    return label


def _classify_create(tokens: tuple[Token, ...]) -> str:
    if len(tokens) < 2 or tokens[1].kind != WORD:
        raise UnsafeSqlError("incomplete CREATE statement")

    second = tokens[1].text.upper()
    if second == "TABLE":
        name_index = _consume_if_not_exists(tokens, 2)
        if not _has_name(tokens, name_index):
            raise UnsafeSqlError("CREATE TABLE is missing a table name")
        return "CREATE TABLE"

    if second == "UNIQUE":
        if len(tokens) < 3 or not _is_word(tokens[2], "INDEX"):
            raise UnsafeSqlError(
                "only CREATE TABLE and CREATE [UNIQUE] INDEX are permitted"
            )
        return _classify_index(tokens, 3, "CREATE UNIQUE INDEX")

    if second == "INDEX":
        return _classify_index(tokens, 2, "CREATE INDEX")

    raise UnsafeSqlError(
        "only CREATE TABLE and CREATE [UNIQUE] INDEX are permitted"
    )


def classify_statement(statement: Statement) -> str:
    """Return an approval label for a statement or raise :class:`UnsafeSqlError`."""
    tokens = statement.tokens
    if not tokens:
        raise UnsafeSqlError("empty statement")
    if tokens[0].kind != WORD:
        raise UnsafeSqlError("statement does not begin with a SQL keyword")
    if tokens[0].text.upper() != "CREATE":
        raise UnsafeSqlError("this statement type is not permitted")
    return _classify_create(tokens)


def assert_migration_safe(sql: str) -> list[str]:
    """Validate every statement in ``sql`` and return one label per statement.

    Raises :class:`UnsafeSqlError` if the migration is empty, malformed, or contains a
    statement outside the allow-list. Error messages never include the SQL text.
    """
    statements = split_statements(sql)
    if not statements:
        raise UnsafeSqlError("migration contains no SQL statements")

    labels: list[str] = []
    for number, statement in enumerate(statements, start=1):
        try:
            labels.append(classify_statement(statement))
        except UnsafeSqlError as exc:
            raise UnsafeSqlError(f"statement {number}: {exc}") from None
    return labels
