"""
MCP HTTP Streamable Transport handler for 1C MCP Toolkit Proxy.

This module provides the MCP server implementation using the official MCP SDK.
It creates an MCP server with tools for interacting with 1C:Enterprise databases.

The MCP server exposes four tools:
- execute_query: Execute 1C query language queries
- execute_code: Execute arbitrary 1C code
- get_metadata: Get metadata information about 1C database objects
- get_event_log: Get event log entries from 1C database

Validates: Requirements 2.1, 3.1, 4.1, Event Log 1.1
"""

import asyncio
import anyio
import json
import logging
import unicodedata
from typing import Annotated, Any, Dict, List, Literal, Optional, Union

from mcp.server.fastmcp import FastMCP, Context
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ImageContent, TextContent
from pydantic import Field, ValidationError, BeforeValidator

from .command_queue import channel_command_queue
from .config import settings
from .anonymizer import AnonymizerRegistry
from .response_formatter import format_tool_result, is_toon_available
from .tools import (
    ExecuteQueryParams,
    validate_execute_query_params,
    validate_execute_code_params,
    validate_get_metadata_params,
    validate_get_event_log_params,
    validate_types_int_input,
    validate_get_object_by_link_params,
    validate_get_link_of_object_params,
    validate_find_references_to_object_params,
    validate_get_access_rights_params,
    GetBslSyntaxHelpParams,
    GetScreenshotParams,
    HighlightRectItem,
    HighlightRectsParam,
    RegionParams,
)

logger = logging.getLogger(__name__)

# Check TOON availability at startup (Requirement 3.2)
# If TOON format is requested but library not installed, log error and use JSON
if settings.response_format == "toon" and not is_toon_available():
    logger.error(
        "TOON format requested but toon-format library not installed. "
        "Using JSON format instead."
    )


_ZERO_WIDTH_CHARS = {"\u200b", "\u200c", "\u200d", "\ufeff"}


def _strip_internal_execute_query_schema_fields(result: Dict[str, Any]) -> Dict[str, Any]:
    """Remove internal precise-anonymization fields from outward-facing execute_query schema."""
    if not isinstance(result, dict):
        return result
    schema = result.get("schema")
    if not isinstance(schema, dict):
        return result
    columns = schema.get("columns")
    if not isinstance(columns, list):
        return result

    cleaned = dict(result)
    cleaned_schema = dict(schema)
    cleaned_columns: List[Dict[str, Any]] = []
    for column in columns:
        if not isinstance(column, dict):
            cleaned_columns.append(column)
            continue
        cleaned_column = dict(column)
        cleaned_column.pop("anonymization_mode", None)
        cleaned_column.pop("reference_presentation_mode", None)
        cleaned_columns.append(cleaned_column)
    cleaned_schema["columns"] = cleaned_columns
    cleaned["schema"] = cleaned_schema
    return cleaned


def _normalize_for_scan(text: str) -> str:
    """
    Normalize input for keyword scanning.

    - NFKC normalization to reduce Unicode representation variance
    - remove zero-width characters often used for obfuscation
    """
    normalized = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in normalized if ch not in _ZERO_WIDTH_CHARS)


def _is_ident_start(ch: str) -> bool:
    """Return True if character can start a 1C identifier."""
    return ch == "_" or ch.isalpha()


def _is_ident_part(ch: str) -> bool:
    """Return True if character can be a part of a 1C identifier."""
    return ch == "_" or ch.isalnum()


def _tokenize_1c_code(code: str) -> List[tuple]:
    """
    Tokenize a minimal subset of 1C code for safe keyword detection.

    The tokenizer intentionally ignores comments and string literals to avoid
    false positives from plain text.
    """
    tokens: List[tuple] = []
    i = 0
    n = len(code)

    while i < n:
        ch = code[i]

        if ch.isspace():
            i += 1
            continue

        if ch == "/" and i + 1 < n:
            nxt = code[i + 1]
            # // line comment
            if nxt == "/":
                i += 2
                while i < n and code[i] not in ("\n", "\r"):
                    i += 1
                continue
            # /* block comment */
            if nxt == "*":
                i += 2
                while i + 1 < n and not (code[i] == "*" and code[i + 1] == "/"):
                    i += 1
                i = i + 2 if i + 1 < n else n
                continue

        # 1C string literal: "text", escaped quote is doubled ""
        if ch == '"':
            i += 1
            while i < n:
                if code[i] == '"':
                    if i + 1 < n and code[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue

        # Keep single-quoted text out of analysis too (can appear in embedded text)
        if ch == "'":
            i += 1
            while i < n:
                if code[i] == "'":
                    if i + 1 < n and code[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue

        if _is_ident_start(ch):
            start = i
            i += 1
            while i < n and _is_ident_part(code[i]):
                i += 1
            tokens.append(("IDENT", code[start:i]))
            continue

        if ch == ".":
            tokens.append(("DOT", ch))
            i += 1
            continue
        if ch == "(":
            tokens.append(("LPAREN", ch))
            i += 1
            continue
        if ch == ")":
            tokens.append(("RPAREN", ch))
            i += 1
            continue

        tokens.append(("SYMBOL", ch))
        i += 1

    return tokens


def _collect_called_identifiers(code: str) -> set:
    """
    Return canonical names of identifiers used as calls in code.

    We treat IDENT followed by LPAREN as a call context.
    """
    tokens = _tokenize_1c_code(code)
    called: set = set()
    for idx, (kind, value) in enumerate(tokens):
        if kind != "IDENT":
            continue
        if idx + 1 < len(tokens) and tokens[idx + 1][0] == "LPAREN":
            called.add(value.casefold())
    return called


def _collect_nondotted_identifiers(code: str) -> set:
    """
    Return canonical names of identifiers that appear NOT preceded by a dot.

    Used to detect eval operators (Выполнить/Вычислить) invoked as language
    primitives (`Выполнить(...)`, `Выполнить Код`) while allowing object methods
    (`Запрос.Выполнить()`), which are always preceded by a DOT token.
    """
    tokens = _tokenize_1c_code(code)
    nondotted: set = set()
    for idx, (kind, value) in enumerate(tokens):
        if kind != "IDENT":
            continue
        if idx > 0 and tokens[idx - 1][0] == "DOT":
            continue
        nondotted.add(value.casefold())
    return nondotted


# Mandatory critical sinks — always enforced, independent of settings.dangerous_keywords.
# These are NOT configurable via the DANGEROUS_KEYWORDS env var so an operator override
# of the denylist cannot silently disable them (mirrored in Module.bsl).
# EVAL_KEYWORDS are matched only when used NOT as an object method (not preceded by a dot),
# which blocks the string-built `Выполнить("...")` bypass while keeping `Запрос.Выполнить()`.
EVAL_KEYWORDS = ["Выполнить", "Execute", "Вычислить", "Eval"]
# OS command primitives — matched as calls (IDENT + LPAREN), always enforced.
MANDATORY_CALL_KEYWORDS = ["ЗапуститьПриложение", "RunApp", "КомандаСистемы", "System"]


def find_dangerous_keywords(code: str, dangerous_keywords: list) -> list:
    """
    Find dangerous keywords in the given code.
    
    Args:
        code: The code to check
        dangerous_keywords: List of dangerous keywords to search for
        
    Returns:
        List of found dangerous keywords (case-preserved from the keyword list)
    """
    normalized_code = _normalize_for_scan(code)
    called_identifiers = _collect_called_identifiers(normalized_code)
    nondotted_identifiers = _collect_nondotted_identifiers(normalized_code)

    found: list = []
    seen: set = set()

    def _match(keywords: list, identifier_set: set) -> None:
        for keyword in keywords:
            canonical_keyword = _normalize_for_scan(keyword).casefold()
            if not canonical_keyword or canonical_keyword in seen:
                continue
            if canonical_keyword in identifier_set:
                found.append(keyword)
                seen.add(canonical_keyword)

    # Configurable denylist + mandatory OS commands: matched as calls (IDENT + LPAREN).
    _match(dangerous_keywords, called_identifiers)
    _match(MANDATORY_CALL_KEYWORDS, called_identifiers)
    # Eval primitives: matched only when NOT used as an object method (not after a dot).
    _match(EVAL_KEYWORDS, nondotted_identifiers)

    return found

# Create the MCP server instance
mcp = FastMCP(
    name="1C MCP Toolkit Proxy",
    instructions="""
    This MCP server provides tools for interacting with 1C:Enterprise databases.

    Available tools:
    - execute_query: Execute queries in 1C query language
    - execute_code: Execute arbitrary 1C code (with safety restrictions)
    - get_metadata: Get information about database structure and metadata
    - get_event_log: Get event log entries with filtering by date, level, and event type
    - get_object_by_link: Get 1C object data by navigation link
    - get_link_of_object: Generate a 1C navigation link from an object description
    - find_references_to_object: Find references to a given object across metadata collections
    - get_access_rights: Get role permissions for a metadata object and optionally effective rights for a user

    The server acts as a proxy between AI agents and 1C:Enterprise,
    forwarding commands to a connected 1C processing client.
    """,
    # Internal network deployment: disable DNS rebinding protection / Host header allowlist.
    # Otherwise MCP SDK will reject non-localhost Host headers with 421.
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


async def _execute_1c_command(tool: str, params: Dict[str, Any], channel: str = "default", timeout: Optional[float] = None) -> Dict[str, Any]:
    from .consumer_registry import consumer_registry, current_consumer, ConsumerChanged
    duration = float(timeout if timeout is not None else settings.timeout)
    async def bound_call():
        # Bound the initial wait only; dictionary commands have their own timeouts.
        with anyio.fail_after(duration):
            owner = await consumer_registry.wait(channel)
        token = current_consumer.set(owner)
        try:
            if owner.mode == 'server_host':
                from .consumer_registry import HOST_TOOLS
                if tool not in HOST_TOOLS:
                    reason = {
                        'get_screenshot': 'нет клиентского интерфейса для захвата экрана',
                        'restart_1c_session': 'нет клиентского сеанса для закрытия или перезапуска',
                        'close_1c_session': 'нет клиентского сеанса для закрытия или перезапуска',
                        'submit_for_deanonymization': 'нет пользовательского интерфейса для подтверждения деанонимизации',
                    }.get(tool, 'эта команда не поддерживается при серверном запуске')
                    return {'success': False, 'error': f'Инструмент {tool} недоступен: обработка работает на сервере 1С, {reason}.'}
                if tool == 'execute_code' and params.get('execution_context') == 'client':
                    return {'success': False, 'error': 'execute_code с execution_context="client" недоступен: обработка работает на сервере 1С. Поддерживается только execution_context="server".'}
                if tool not in owner.tools:
                    return {'success': False, 'error': f'Инструмент {tool} недоступен в текущем серверном подключении.'}
                if owner.anon_confirm and tool not in ('get_metadata', 'get_link_of_object', 'get_bsl_syntax_help'):
                    return {'success': False, 'error': 'Для передачи данных требуется подтверждение анонимизации в клиентском режиме.'}
                if tool != "get_bsl_syntax_help":
                    (await AnonymizerRegistry.get_async(channel)).mapper.validate_tokens(params)
            result = await _execute_bound_1c_command(tool, params, channel, duration)
            consumer_registry.check(owner)
            return result
        finally:
            current_consumer.reset(token)
    try:
        return await bound_call()
    except (TimeoutError, asyncio.TimeoutError):
        return {'success': False, 'error': 'Timeout waiting for the 1C consumer or its response'}
    except (ConsumerChanged, ValueError):
        return {'success': False, 'error': '1C owner changed or anonymization token is unknown; request fresh data'}
    except Exception:
        logger.exception('Failed to finalize 1C command')
        return {'success': False, 'error': 'Proxy could not safely process the command; no source data returned'}


async def _execute_bound_1c_command(tool: str, params: Dict[str, Any], channel: str = "default", timeout: Optional[float] = None) -> Dict[str, Any]:
    """
    Execute a command on the 1C client and wait for the result.

    Args:
        tool: Name of the tool (execute_query, execute_code, get_metadata)
        params: Parameters for the tool
        channel: Channel ID for routing the command
        timeout: Override timeout in seconds (uses settings.timeout if None)

    Returns:
        Result from 1C processing

    Validates: Requirements 6.2, 6.3
    - 6.2: Прокси возвращает понятную ошибку если обработка 1С не подключена
    - 6.3: Таймаут запроса к 1С не блокирует прокси для других операций
    """
    effective_timeout = float(timeout if timeout is not None else settings.timeout)
    # Check if 1C client is connected by checking if there was recent activity
    # If there are too many pending commands, 1C might not be connected
    channel_stats = await channel_command_queue.get_stats()
    pending_count = sum(channel_stats.values())
    logger.debug(f"Executing {tool} command on channel '{channel}', pending commands: {pending_count}")
    
    # Warning if many commands are pending (possible 1C disconnection)
    if pending_count > 10:
        logger.warning(
            f"High number of pending commands ({pending_count}). "
            "1C processing might be disconnected or slow."
        )
    
    from .consumer_registry import current_consumer
    owner = current_consumer.get()
    server_help = owner is not None and owner.mode == 'server_host' and tool == 'get_bsl_syntax_help'

    # Documentation is literal in server-host mode; ordinary clients retain their policy.
    _do_anon = (
        settings.anonymization_enabled
        and not server_help
        and tool in settings.anonymization_tools
    )
    requested_schema = bool(params.get("include_schema", False)) if tool == "execute_query" else False

    # De-tokenize params before sending to 1C
    if _do_anon:
        anon = await AnonymizerRegistry.get_async(channel)
        await AnonymizerRegistry.ensure_dictionary_loaded(channel)
        params = anon.detokenize_params_for_tool(params, tool)
        # Request-boundary eviction: prune AFTER detokenization so tokens this
        # request references are LRU-touched (and survive) before old ones are
        # evicted. Mandatory finalizer — runs for every anonymized tool-call,
        # regardless of tool or whether params existed. No-op when cap is 0.
        anon.prune()

    if not _do_anon:
        from .consumer_registry import current_consumer
        owner = current_consumer.get()
        if owner is not None and owner.mode == 'server_host' and not server_help:
            anon = await AnonymizerRegistry.get_async(channel)
            params = anon.detokenize_params_for_tool(params, tool)
            anon.prune()

    params_for_1c = dict(params)
    if _do_anon and tool == "execute_query":
        # Schema is needed internally for anonymization even when the agent did not
        # request it. Visibility in the final response is handled after anonymization.
        params_for_1c["include_schema"] = True

    # Add command to channel queue
    # Preparation does not consume the timeout of the command itself.
    command_id = await channel_command_queue.add_command(channel, tool, params_for_1c, timeout=effective_timeout)
    logger.info(f"Command {command_id} added to channel '{channel}': tool={tool}")

    source_metadata = {}
    try:
        # Wait for result with timeout (non-blocking for other operations)
        # Validates: Requirement 6.3 - timeout doesn't block proxy for other operations
        result = await channel_command_queue.wait_for_result(
            command_id,
            timeout=effective_timeout
        )
        logger.info(f"Command {command_id} completed successfully on channel '{channel}'")
        from .consumer_registry import check_current
        check_current()
        if isinstance(result, dict) and "base" in result:
            source_metadata = {"base": result["base"]}

        # Anonymize response before formatting
        if _do_anon:
            result = anon.anonymize_response(result, tool_name=tool)

        if _do_anon and tool == "execute_query" and not requested_schema and isinstance(result, dict):
            result = dict(result)
            result.pop("schema", None)
        elif _do_anon and tool == "execute_query" and requested_schema and isinstance(result, dict):
            result = _strip_internal_execute_query_schema_fields(result)

        from .consumer_registry import current_consumer
        owner = current_consumer.get()
        if owner is not None and owner.mode == 'server_host' and tool == 'get_object_by_link' and isinstance(result, dict):
            result = dict(result)
            result.pop('schema', None)

        # Format result based on configuration (Requirement 2.1, 2.2, 5.1, 5.2, 5.3)
        return format_tool_result(result, settings.response_format)
    except asyncio.TimeoutError:
        # Validates: Requirement 6.2 - clear error message when 1C not responding
        logger.error(f"Command {command_id} timed out after {effective_timeout}s on channel '{channel}'")
        return {
            "success": False,
            "error": f"Таймаут ожидания ответа от 1С на канале '{channel}' (>{effective_timeout}с). "
                     "Убедитесь, что клиент 1С подключён с тем же channel ID. / "
                     f"Timeout waiting for 1C response on channel '{channel}' (>{effective_timeout}s). "
                     "Make sure 1C client is connected with the same channel ID.",
            **source_metadata,
        }
    except KeyError as e:
        logger.error(f"Command {command_id} not found: {e}")
        return {
            "success": False,
            "error": f"Команда не найдена: {e} / Command not found: {e}",
            **source_metadata,
        }
    except Exception as e:
        # Catch any unexpected errors
        from .consumer_registry import current_consumer
        owner = current_consumer.get()
        if owner is not None and owner.mode == 'server_host':
            if source_metadata:
                logger.exception('Failed to finalize the received 1C result')
                return {"success": False, "error": "Proxy could not safely process the command; no source data returned", **source_metadata}
            raise
        logger.exception(f"Unexpected error executing command {command_id}: {e}")
        return {
            "success": False,
            "error": f"Внутренняя ошибка прокси: {str(e)} / Internal proxy error: {str(e)}",
            **source_metadata,
        }


def _get_channel_from_context(ctx: Context) -> str:
    """
    Extract channel from MCP Context.
    
    Args:
        ctx: MCP Context object
        
    Returns:
        Channel ID or "default" if not found.
    """
    channel = "default"
    try:
        if ctx.request_context and ctx.request_context.request:
            channel = ctx.request_context.request.scope.get("channel", "default")
    except Exception:
        pass
    return channel


@mcp.tool()
async def execute_query(
    ctx: Context,
    query: str,
    params: Optional[Dict[str, Any]] = None,
    limit: Optional[int] = None,
    include_schema: Optional[bool] = None
) -> Dict[str, Any]:
    """
    Execute a query in 1C query language and return the results.
    
    This tool executes queries on the 1C:Enterprise database using the 1C query language.
    Results are returned as JSON or TOON format.
    
    Args:
        ctx: MCP Context (injected automatically)
        query: The query text in 1C query language (e.g., "ВЫБРАТЬ * ИЗ Справочник.Номенклатура")
        params: Optional dictionary of query parameters (e.g., {"Param1": "value1"}).
               Parameter values can be:
               - Simple values (string, number, boolean, date)
               - Object references in format: {"_objectRef": true, "УникальныйИдентификатор": "uuid-string", "ТипОбъекта": "СправочникСсылка.Контрагенты"}
                 Object references are automatically converted to actual 1C references before query execution.
        limit: Maximum number of rows to return (default: 100, max: 1000)
        include_schema: Include column type schema in response (default: False)
        
    Returns:
        Dictionary with:
        - success: Boolean indicating if the query executed successfully
        - data: Array of result objects in JSON or TOON format (if successful)
        - schema: Column type information (if include_schema=True and successful)
        - limit, returned: Effective row limit and number of rows returned on success
        - truncated, has_more: Both true only if the limit omitted rows. Narrow the query to retrieve them.
        - error: Error message (if failed)
        
    Examples:
        # Simple parameter
        execute_query(
            query="ВЫБРАТЬ Код, Наименование ИЗ Справочник.Номенклатура ГДЕ Код = &КодТовара",
            params={"КодТовара": "001"},
            limit=100,
            include_schema=True
        )
        
        # Object reference parameter (from previous execute_query result)
        execute_query(
            query="ВЫБРАТЬ * ИЗ Документ.РеализацияТоваровУслуг ГДЕ Контрагент = &МойКонтрагент",
            params={
                "МойКонтрагент": {
                    "_objectRef": true,
                    "УникальныйИдентификатор": "a1b2c3d4-e5f6-7890-1234-567890abcdef",
                    "ТипОбъекта": "СправочникСсылка.Контрагенты"
                }
            },
            limit=50
        )
    """
    channel = _get_channel_from_context(ctx)
    logger.info(f"execute_query on channel '{channel}': query length={len(query)}")
    
    # Validate parameters using Pydantic model (applies defaults automatically)
    # Build dict excluding None values so Pydantic applies Field defaults
    # Validates: Requirement 6.4 - JSON serialization/deserialization errors with clear messages
    try:
        params_dict = {
            "query": query,
            "params": params,
            "limit": limit,
            "include_schema": include_schema
        }
        # Remove None values to let Pydantic apply defaults
        params_dict = {k: v for k, v in params_dict.items() if v is not None}
        
        validated = ExecuteQueryParams.model_validate(params_dict)
    except ValidationError as e:
        # Format error with field name for clarity
        if e.errors():
            first_error = e.errors()[0]
            field_name = first_error.get('loc', ['unknown'])[0] if first_error.get('loc') else 'unknown'
            error_msg = first_error.get('msg', str(e))
            error_detail = f"Field '{field_name}': {error_msg}"
        else:
            error_detail = str(e)
        
        logger.warning(f"execute_query validation failed: {error_detail}")
        return {
            "success": False,
            "error": f"Ошибка валидации параметров: {error_detail} / Parameter validation failed: {error_detail}"
        }
    except ValueError as e:
        logger.warning(f"execute_query validation failed: {e}")
        return {
            "success": False,
            "error": f"Ошибка валидации параметров: {str(e)} / Parameter validation failed: {str(e)}"
        }
    except TypeError as e:
        logger.warning(f"execute_query type error: {e}")
        return {
            "success": False,
            "error": f"Ошибка типа данных: {str(e)} / Type error: {str(e)}"
        }
    
    result = await _execute_1c_command("execute_query", {
        "query": validated.query,
        "params": validated.params or {},
        "limit": validated.limit,
        "include_schema": validated.include_schema
    }, channel=channel)
    
    return result


@mcp.tool()
async def execute_code(ctx: Context, code: str, execution_context: Literal["server", "client"] = "server") -> Dict[str, Any]:
    """
    Execute arbitrary code in 1C language.

    The execution context is controlled by the execution_context parameter:
    - 'server' (default): code runs in НаСервереБезКонтекста — DB access, 1C objects, no form context.
    - 'client': code runs in НаКлиенте — form attributes (ЭтаФорма), UI functions, no DB queries.

    The result is returned from the 'Результат' (Result) variable as JSON or TOON format.

    Important limitations (code is executed as a statement block, not a full module):
    - Do NOT declare procedures/functions (`Процедура/Функция`) inside the snippet.
    - Do NOT use `Возврат` (Return). Instead assign a value to `Результат`.

    WARNING: Some dangerous operations are blocked for safety reasons.

    Args:
        ctx: MCP Context (injected automatically)
        code: The 1C code to execute. Use 'Результат = ...' to return a value.
        execution_context: Optional['server'|'client'], default='server'.

    Returns:
        Dictionary with:
        - success: Boolean indicating if the code executed successfully
        - data: The value of 'Результат' variable in JSON or TOON format (if successful)
        - error: Error message with line number (if failed)

    Example:
        execute_code(code="Результат = ТекущаяДата();")
        execute_code(code="Результат = ЭтаФорма.Наименование;", execution_context="client")
    """
    channel = _get_channel_from_context(ctx)
    logger.info(f"execute_code on channel '{channel}': code length={len(code)}")
    
    # Validate parameters using Pydantic model
    # Validates: Requirement 6.4 - JSON serialization/deserialization errors with clear messages
    try:
        validated = validate_execute_code_params(code=code, execution_context=execution_context)
    except ValidationError as e:
        error_msg = e.errors()[0]['msg'] if e.errors() else str(e)
        logger.warning(f"execute_code validation failed: {error_msg}")
        return {
            "success": False,
            "error": f"Ошибка валидации параметров: {error_msg} / Parameter validation failed: {error_msg}"
        }
    except ValueError as e:
        logger.warning(f"execute_code validation failed: {e}")
        return {
            "success": False,
            "error": f"Ошибка валидации параметров: {str(e)} / Parameter validation failed: {str(e)}"
        }
    except TypeError as e:
        logger.warning(f"execute_code type error: {e}")
        return {
            "success": False,
            "error": f"Ошибка типа данных: {str(e)} / Type error: {str(e)}"
        }
    
    # Check for dangerous keywords (blacklist validation)
    # Validates: Requirement 3.5 - mechanism for blocking dangerous operations
    found_dangerous = find_dangerous_keywords(validated.code, settings.dangerous_keywords)
    
    if found_dangerous:
        keywords_str = ", ".join(found_dangerous)
        if settings.allow_dangerous_with_approval:
            # Approval mode: send to 1C with requires_approval flag
            logger.info(f"Dangerous code requires approval: {found_dangerous}")
            result = await _execute_1c_command("execute_code", {
                "code": validated.code,
                "execution_context": validated.execution_context,
                "requires_approval": True,
                "dangerous_keywords": found_dangerous
            }, channel=channel)
        else:
            # Block mode (default): reject dangerous code
            logger.warning(f"Blocked dangerous operation: {found_dangerous}")
            return {
                "success": False,
                "error": f"Операция запрещена: код содержит опасные ключевые слова: {keywords_str} / "
                         f"Operation not allowed: code contains dangerous keywords: {keywords_str}",
                "dangerous_keywords": found_dangerous,
            }
    else:
        # Safe code: execute normally
        result = await _execute_1c_command("execute_code", {
            "code": validated.code,
            "execution_context": validated.execution_context,
        }, channel=channel)
    
    return result


@mcp.tool()
async def get_metadata(
    ctx: Context,
    filter: Optional[str] = None,
    meta_type: Optional[Union[str, List[str]]] = None,
    name_mask: Optional[str] = None,
    limit: int = 100,
    sections: Optional[List[str]] = None,
    offset: int = 0,
    extension_name: Optional[str] = None,
    attribute_mask: Optional[str] = None,
    types_limit: Optional[Annotated[int, BeforeValidator(validate_types_int_input)]] = None,
    types_offset: Optional[Annotated[int, BeforeValidator(validate_types_int_input)]] = None
) -> Dict[str, Any]:
    """
    Get metadata information about 1C database objects.

    This tool returns information about the structure of the 1C database in JSON format.

    Usage modes:
    1. Summary (root types): No parameters (filter/meta_type/name_mask not provided)
       Returns:
         - data: list of root metadata types with counts (Тип, Количество)
         - configuration: configuration/platform info (when available) as a top-level field

    2. Filtered list: Use 'meta_type' and/or 'name_mask' parameters
       Example: meta_type="Документ", name_mask="реализ"
       Returns: List of objects matching the criteria.
       Each item includes: ПолноеИмя, Синоним.
       List results are sorted by ПолноеИмя and support pagination via offset.
       List mode response always includes pagination metadata:
         - truncated, limit, returned, count, offset, has_more, next_offset
       Fields truncated/has_more indicate whether more results exist.

    3. Detailed structure: Use 'filter' parameter with exact full name
       Example: filter="Справочник.Номенклатура"
       Returns: Full structure with attributes, dimensions, resources, tabular sections

    3a. Specific collection element: Use 'filter' with full path to element
       Collection names use singular segment names (Реквизит, Измерение, Ресурс, ТабличнаяЧасть):
         filter="Справочник.Контрагенты.Реквизит.ИНН"
         filter="РегистрНакопления.Остатки.Измерение.Номенклатура"
         filter="РегистрНакопления.Остатки.Ресурс.Количество"
         filter="Задача.Задача.РеквизитАдресации.Исполнитель"
         filter="Справочник.Контрагенты.СтандартныйРеквизит.Наименование"
         filter="Документ.Реализация.ТабличнаяЧасть.Товары"
         filter="Документ.Реализация.ТабличнаяЧасть.Товары.Реквизит.Номенклатура"
       Use with sections=["properties"] to get extended element properties
       (ПроверкаЗаполнения, ЗначениеЗаполнения, Ведущее, Использование, etc.)

    4. Extensions support: Use 'extension_name' parameter
       - extension_name not provided: work with main configuration (default)
       - extension_name="": get list of all connected extensions
       - extension_name="ExtensionName": work with objects inside the specified extension

    5. Attribute search: Use 'attribute_mask' parameter
       Find all attributes (реквизиты/измерения/ресурсы/реквизиты ТЧ) whose name or synonym
       contains the given substring (case-insensitive).
       Returns same list contract as mode 2: data=[{ПолноеИмя, Синоним},...], count, has_more, etc.
       ПолноеИмя is in singular format — usable as filter (round-trip: data[0]["ПолноеИмя"]).
       Compatible with meta_type, name_mask, filter (root object), extension_name (specific).
       NOTE: extension_name="" (list extensions) takes priority, attribute_mask is ignored.
       INCOMPATIBLE with sections (returns error). Round-trip for details:
         pass data[0]["ПолноеИмя"] as filter, then use sections.

    6. Paginated types of one typed field: filter + types_limit/types_offset
       filter points to a single typed field (Реквизит/СтандартныйРеквизит/Измерение/Ресурс/
       РеквизитАдресации/ТЧ...Реквизит, e.g. "Справочник.Объект.Реквизит.Статус").
       In ANY structure response each field's Тип shows at most 20 type names; when any field
       of an array has more than 20 types, columns total_types_count/shown_types_count are
       added to ALL rows of that array (per-array decision). The addressed field response
       returns Тип (same <=20 rule) plus data.types = {count, limit, offset, returned,
       truncated, has_more, next_offset, items[]} with full type strings.
       Continue with types_offset=types.next_offset while types.has_more=true; starting from
       types_offset=shown_types_count returns the remaining types of a shortened field.
       types_limit (default 100, max 200) / types_offset (default 0, max 1000000) are
       FORBIDDEN for object/tabular-section structure requests and incompatible with
       attribute_mask, meta_type, name_mask, extension_name="". Existing limit/offset
       do NOT paginate types.

    Args:
        ctx: MCP Context (injected automatically)
        filter: Full name of object (e.g., "Справочник.Номенклатура") or full path to collection element
               (e.g., "Справочник.Контрагенты.Реквизит.ИНН",
               "РегистрНакопления.Остатки.Измерение.Номенклатура",
               "Документ.Реализация.ТабличнаяЧасть.Товары.Реквизит.Номенклатура")
        meta_type: Object type filter for list (string or list). Use "*" to list across all root types.
        name_mask: Search mask for name/synonym (case-insensitive substring search)
        limit: Maximum number of objects in list (default: 100, max: 1000)
        sections: Detail sections to include (works only with filter). Supported: properties, forms, commands, layouts, predefined, movements, characteristics (movements is only available for Документ objects)
        offset: Offset for pagination in list mode (default: 0)
        extension_name: Extension name (None=main config, ""=list extensions, "Name"=extension objects).
                       Whitespace-only values are rejected.
        attribute_mask: Search mask for attribute name/synonym (case-insensitive substring).
                       Returns list contract: data=[{ПолноеИмя, Синоним},...].
                       ПолноеИмя can be used directly as filter (round-trip).
                       INCOMPATIBLE with sections (returns error).
        types_limit: Page size for the full list of allowed types of ONE addressed typed field
                    (default 100, max 200). Forbidden for structure requests; incompatible with
                    attribute_mask/meta_type/name_mask/extension_name="". limit/offset do NOT
                    paginate types.
        types_offset: Offset in the types list of one addressed typed field (default 0).
                     Continue with types.next_offset while types.has_more=true;
                     types_offset=shown_types_count returns the remaining types of a shortened field.

    Returns:
        Dictionary with:
        - success: Boolean indicating if the request was successful
         - data: Metadata information in JSON format:
             - Summary: array data of {Тип, Количество} plus optional top-level field configuration
             - List: array of {ПолноеИмя, Синоним}
             - Details: object structure; sections like Реквизиты/ТабличныеЧасти/Измерения/Ресурсы may be omitted if not applicable for the metadata object type (if applicable, they are returned as arrays and may be empty)
             - Extensions list: array of extension properties (ConfigurationExtension), e.g. {Имя, Синоним, Активно, БезопасныйРежим, Версия, УникальныйИдентификатор, Назначение, ОбластьДействия, ...}
        - extension: Extension name (when working with extension objects)
        - error: Error message (if failed)

    Examples:
        # Get summary of root metadata types (counts)
        get_metadata()

        # Get only documents
        get_metadata(meta_type="Документ")

        # Search for objects with "реализ" in name (across all types)
        get_metadata(name_mask="реализ")

        # Get mixed list across all root types
        get_metadata(meta_type="*", limit=50)

        # Get details about a specific catalog
        get_metadata(filter="Справочник.Номенклатура")

        # Get extended properties of a specific attribute
        get_metadata(filter="Справочник.Контрагенты.Реквизит.ИНН", sections=["properties"])

        # Get extended properties of a dimension
        get_metadata(filter="РегистрНакопления.Остатки.Измерение.Номенклатура", sections=["properties"])

        # Get info about a tabular section with its attributes
        get_metadata(filter="Документ.Реализация.ТабличнаяЧасть.Товары")

        # Get extended properties of a tabular section attribute
        get_metadata(filter="Документ.Реализация.ТабличнаяЧасть.Товары.Реквизит.Номенклатура", sections=["properties"])

        # Get extended properties of a standard attribute
        get_metadata(filter="Справочник.Контрагенты.СтандартныйРеквизит.Наименование", sections=["properties"])

        # Get list of all connected extensions
        get_metadata(extension_name="")

        # Get objects from a specific extension
        get_metadata(extension_name="MyExtension", meta_type="Справочник")

        # Get details about an object in extension
        get_metadata(extension_name="MyExtension", filter="Справочник.МойСправочник")

        # Find all 'Контрагент' attributes across entire configuration
        get_metadata(attribute_mask="контраг")

        # Only in documents
        get_metadata(attribute_mask="контраг", meta_type="Документ")

        # Round-trip: use result as filter for details
        matches = get_metadata(attribute_mask="контраг")["data"]
        get_metadata(filter=matches[0]["ПолноеИмя"], sections=["properties"])
    """
    channel = _get_channel_from_context(ctx)
    logger.info(f"get_metadata on channel '{channel}': filter={filter}, meta_type={meta_type}, name_mask={name_mask}, limit={limit}, offset={offset}, extension_name={extension_name}, attribute_mask={attribute_mask}, types_limit={types_limit}, types_offset={types_offset}")

    # Validate parameters using Pydantic model
    # Validates: Requirement 6.4 - JSON serialization/deserialization errors with clear messages
    try:
        validated = validate_get_metadata_params(
            filter=filter,
            meta_type=meta_type,
            name_mask=name_mask,
            limit=limit,
            sections=sections,
            offset=offset,
            extension_name=extension_name,
            attribute_mask=attribute_mask,
            types_limit=types_limit,
            types_offset=types_offset
        )
    except ValidationError as e:
        error_msg = e.errors()[0]['msg'] if e.errors() else str(e)
        logger.warning(f"get_metadata validation failed: {error_msg}")
        return {
            "success": False,
            "error": f"Ошибка валидации параметров: {error_msg} / Parameter validation failed: {error_msg}"
        }
    except ValueError as e:
        logger.warning(f"get_metadata validation failed: {e}")
        return {
            "success": False,
            "error": f"Ошибка валидации параметров: {str(e)} / Parameter validation failed: {str(e)}"
        }
    except TypeError as e:
        logger.warning(f"get_metadata type error: {e}")
        return {
            "success": False,
            "error": f"Ошибка типа данных: {str(e)} / Type error: {str(e)}"
        }
    
    # Keep params serialization consistent with REST handler:
    # optional fields with None are omitted instead of being forced to empty strings.
    params_dict = validated.model_dump(exclude_none=True)

    result = await _execute_1c_command("get_metadata", params_dict, channel=channel)
    
    return result


@mcp.tool()
async def get_event_log(
    ctx: Context,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    levels: Optional[List[str]] = None,
    events: Optional[List[str]] = None,
    limit: int = 100,
    object_description: Optional[Dict[str, Any]] = None,
    link: Optional[str] = None,
    data: Optional[str] = None,
    metadata_type: Optional[List[str]] = None,
    user: Optional[List[str]] = None,
    session: Optional[List[int]] = None,
    application: Optional[List[str]] = None,
    computer: Optional[str] = None,
    comment_contains: Optional[str] = None,
    transaction_status: Optional[str] = None,
    same_second_offset: int = 0
) -> Dict[str, Any]:
    """
    Get event log entries from 1C database with filtering options and cursor pagination.

    This tool retrieves entries from the 1C event log (Журнал регистрации)
    with optional filtering by date range, importance level, event type,
    and additional filters for data object, metadata type, user, session, etc.
    Results are returned as JSON or TOON format.

    Supports cursor pagination for iterating through large result sets:
    - Response includes last_date, next_same_second_offset, and has_more
    - For next page: use last_date as start_date and next_same_second_offset as same_second_offset

    Args:
        start_date: Start date in ISO 8601 format (YYYY-MM-DDTHH:MM:SS).
                   If not provided, no start date filter is applied.
                   For pagination: use last_date from previous response.
        end_date: End date in ISO 8601 format (YYYY-MM-DDTHH:MM:SS).
                 If not provided, no end date filter is applied.
        levels: List of importance levels to filter by.
               Valid values: "Information", "Warning", "Error", "Note".
               If not provided, all levels are returned.
        events: List of event types to filter by (e.g., "_$Data$_.New", "_$Session$_.Start").
               If not provided, all event types are returned.
        limit: Maximum number of records to return (default: 100, max: 1000).
        object_description: Object description from execute_query results.
                          Priority: object_description > link > data.
                          Example: {"_objectRef": true, "УникальныйИдентификатор": "...", "ТипОбъекта": "..."}
        link: Navigation link in format e1cib/data/Type.Name?ref=HexGUID.
             Priority: object_description > link > data.
             Example: "e1cib/data/Документ.РеализацияТоваровУслуг?ref=..."
        data: Reference to data object (navigation link) - for backward compatibility.
              Priority: object_description > link > data.
              Example: "e1cib/data/Документ.РеализацияТоваровУслуг?ref=..."
        metadata_type: List of metadata object types to filter by.
                       Example: ["Документ.РеализацияТоваровУслуг", "Справочник.Номенклатура"].
        user: List of user names to filter by.
        session: List of session numbers to filter by.
        application: List of application types to filter by.
                    Valid values: "ThinClient", "WebClient", "ThickClient",
                    "BackgroundJob", "Designer", "COMConnection",
                    "Server", "WebService", "HTTPService", "ODataInterface",
                    "MobileAppClient", "MobileAppServer", "MobileAppBackgroundJob",
                    "MobileClient", "MobileStandaloneServer",
                    "FileVariantBackgroundJob", "FileVariantServerSide",
                    "WebSocket", "FileVariantWebSocket",
                    "1CV8C", "1CV8".
        computer: Computer name to filter by.
        comment_contains: Substring to search in comment (case-insensitive).
        transaction_status: Transaction status to filter by.
                           Valid values: "Committed", "RolledBack", "NotApplicable", "Unfinished".
        same_second_offset: Skip N records with the same second as start_date (for pagination).
                           For pagination: use next_same_second_offset from previous response.
                           Requires start_date to be specified.

    Returns:
        Dictionary with:
        - success: Boolean indicating if the request was successful
        - data: Array of event log entries in JSON or TOON format (if successful), each containing:
            - date: Event timestamp
            - level: Importance level (Information, Warning, Error, Note)
            - event: Event type
            - comment: Event description/comment
            - user: User name
            - metadata: Metadata object name
            - data_presentation: Data presentation string
            - session: Session number
            - application: Application type
            - computer: Computer name
            - transaction_status: Transaction status
        - count: Number of returned records
        - last_date: ISO 8601 date of last record (cursor for pagination, only with date filter)
        - next_same_second_offset: Accumulated offset for next page (only with date filter)
        - has_more: Boolean indicating if there are more records (only with date filter)
        - error: Error message (if failed)

    Example:
        # Get all errors from the last day
        get_event_log(
            start_date="2024-01-15T00:00:00",
            end_date="2024-01-15T23:59:59",
            levels=["Error", "Warning"],
            limit=100
        )

        # Pagination example - page 1
        result = get_event_log(
            start_date="2024-01-01T00:00:00",
            end_date="2024-01-31T23:59:59",
            levels=["Error"],
            limit=100
        )
        # Response: last_date="2024-01-15T14:30:45", next_same_second_offset=3, has_more=true

        # Pagination example - page 2
        result = get_event_log(
            start_date="2024-01-15T14:30:45",  # last_date from page 1
            end_date="2024-01-31T23:59:59",
            levels=["Error"],
            limit=100,
            same_second_offset=3  # next_same_second_offset from page 1
        )

        # Get entries for specific object using object_description
        get_event_log(
            object_description={
                "_objectRef": True,
                "УникальныйИдентификатор": "ba7e5a3d-1234-5678-9abc-def012345678",
                "ТипОбъекта": "ДокументСсылка.РеализацияТоваровУслуг"
            }
        )

        # Get entries for specific metadata type and user
        get_event_log(
            metadata_type=["Документ.РеализацияТоваровУслуг"],
            user=["Иванов"],
            application=["ThinClient", "WebClient"],
            comment_contains="ошибка"
        )
    """
    channel = _get_channel_from_context(ctx)
    logger.info(
        f"get_event_log on channel '{channel}': start_date={start_date}, end_date={end_date}, "
        f"levels={levels}, events={events}, limit={limit}, object_description={object_description is not None}, "
        f"link={link}, data={data}, metadata_type={metadata_type}, user={user}, session={session}, "
        f"application={application}, computer={computer}, "
        f"comment_contains={comment_contains}, transaction_status={transaction_status}"
    )
    
    # Validate parameters using Pydantic model
    try:
        validated = validate_get_event_log_params(
            start_date=start_date,
            end_date=end_date,
            levels=levels,
            events=events,
            limit=limit,
            object_description=object_description,
            link=link,
            data=data,
            metadata_type=metadata_type,
            user=user,
            session=session,
            application=application,
            computer=computer,
            comment_contains=comment_contains,
            transaction_status=transaction_status,
            same_second_offset=same_second_offset
        )
    except ValidationError as e:
        error_msg = e.errors()[0]['msg'] if e.errors() else str(e)
        logger.warning(f"get_event_log validation failed: {error_msg}")
        return {
            "success": False,
            "error": f"Ошибка валидации параметров: {error_msg} / Parameter validation failed: {error_msg}"
        }
    except ValueError as e:
        logger.warning(f"get_event_log validation failed: {e}")
        return {
            "success": False,
            "error": f"Ошибка валидации параметров: {str(e)} / Parameter validation failed: {str(e)}"
        }
    except TypeError as e:
        logger.warning(f"get_event_log type error: {e}")
        return {
            "success": False,
            "error": f"Ошибка типа данных: {str(e)} / Type error: {str(e)}"
        }
    
    # Create command for the queue with validated parameters
    # Use exclude_none=True to avoid sending null values to 1C
    # This prevents issues with 1C treating JSON null as Null (not Неопределено)
    params_dict = validated.model_dump(exclude_none=True)
    result = await _execute_1c_command("get_event_log", params_dict, channel=channel)
    
    return result


@mcp.tool()
async def get_object_by_link(ctx: Context, link: str) -> Dict[str, Any]:
    """
    Get 1C object data by navigation link.

    This tool retrieves complete object data from the 1C:Enterprise database
    using a navigation link. The link format is e1cib/data/Type.Name?ref=HexGUID
    for standard objects. For external data sources:
    - Object tables (single key): e1cib/data/ВнешнийИсточникДанных.Source.Таблица.TableName?ref=Value
    - Non-object tables (composite key): e1cib/data/ВнешнийИсточникДанных.Source.Таблица.TableName?FieldName=Value
    Results are returned as JSON or TOON format.

    Args:
        ctx: MCP Context (injected automatically)
        link: Navigation link. Standard objects: e1cib/data/Type.Name?ref=HexGUID (32 hex chars).
              External data sources: e1cib/data/ВнешнийИсточникДанных.Source.Таблица.TableName
              - Object tables: ?ref=Value (e.g., "...Таблица.Заказы?ref=117953")
              - Non-object tables: ?FieldName=Value (e.g., "...Таблица.OrderItems?ID=5&Type=A")

    Returns:
        Dictionary with:
        - success: Boolean indicating if the request was successful
        - data: Object data in JSON or TOON format (if successful), containing:
            - _type: Full metadata type name
            - _presentation: String representation of the object
            - Standard attributes (Код, Наименование, Дата, Номер if applicable)
            - Custom attributes defined in metadata
            - Tabular sections with all rows
        - error: Error message (if failed)

    Example:
        get_object_by_link(
            link="e1cib/data/Справочник.Контрагенты?ref=80c6cc1a7e58902811ebcda8cb07c0f5"
        )
    """
    channel = _get_channel_from_context(ctx)
    logger.info(f"get_object_by_link on channel '{channel}': link={link[:50]}..." if len(link) > 50 else f"get_object_by_link on channel '{channel}': link={link}")
    
    # Validate parameters using Pydantic model
    # Validates: Requirement 1.2 - validate link against navigation link format
    try:
        validated = validate_get_object_by_link_params(link=link)
    except ValidationError as e:
        error_msg = e.errors()[0]['msg'] if e.errors() else str(e)
        logger.warning(f"get_object_by_link validation failed: {error_msg}")
        return {
            "success": False,
            "error": f"Ошибка валидации параметров: {error_msg} / Parameter validation failed: {error_msg}"
        }
    except ValueError as e:
        logger.warning(f"get_object_by_link validation failed: {e}")
        return {
            "success": False,
            "error": f"Ошибка валидации параметров: {str(e)} / Parameter validation failed: {str(e)}"
        }
    except TypeError as e:
        logger.warning(f"get_object_by_link type error: {e}")
        return {
            "success": False,
            "error": f"Ошибка типа данных: {str(e)} / Type error: {str(e)}"
        }
    
    # Execute command on 1C client
    # Validates: Requirement 1.4 - return object data in JSON format
    result = await _execute_1c_command("get_object_by_link", {
        "link": validated.link
    }, channel=channel)
    
    return result


@mcp.tool()
async def get_link_of_object(ctx: Context, object_description: Dict[str, Any]) -> Dict[str, Any]:
    """
    Generate a 1C navigation link from an object description.
    
    This tool converts an object description (returned by execute_query) into a clickable
    navigation link that can be used to open the object directly in 1C.
    
    Use this tool to provide users with clickable links to 1C objects after finding them
    with execute_query.
    
    Args:
        ctx: MCP Context (injected automatically)
        object_description: Object description from execute_query results with fields:
                          - _objectRef: must be true
                          - УникальныйИдентификатор: UUID string
                          - ТипОбъекта: object type (e.g., "СправочникСсылка.Контрагенты")
                          - Представление: string representation (optional)
                          
    Returns:
        Dictionary with:
        - success: Boolean indicating if the request was successful
        - data: Navigation link string (e.g., "e1cib/data/Справочник.Контрагенты?ref=...")
        - error: Error message (if failed)
        
    Example:
        # After finding an object with execute_query
        result = execute_query("SELECT Ref FROM Catalog.Customers WHERE Code = '001'")
        # result.data[0]["Ref"] contains object description
        
        # Generate link
        link_result = get_link_of_object(result.data[0]["Ref"])
        # link_result.link = "e1cib/data/Справочник.Контрагенты?ref=80c6cc1a..."
    """
    channel = _get_channel_from_context(ctx)
    logger.info(f"get_link_of_object on channel '{channel}'")
    
    # Validate parameters using Pydantic model
    try:
        validated = validate_get_link_of_object_params(object_description=object_description)
    except ValidationError as e:
        error_msg = e.errors()[0]['msg'] if e.errors() else str(e)
        logger.warning(f"get_link_of_object validation failed: {error_msg}")
        return {
            "success": False,
            "error": f"Ошибка валидации параметров: {error_msg} / Parameter validation failed: {error_msg}"
        }
    except ValueError as e:
        logger.warning(f"get_link_of_object validation failed: {e}")
        return {
            "success": False,
            "error": f"Ошибка валидации параметров: {str(e)} / Parameter validation failed: {str(e)}"
        }
    except TypeError as e:
        logger.warning(f"get_link_of_object type error: {e}")
        return {
            "success": False,
            "error": f"Ошибка типа данных: {str(e)} / Type error: {str(e)}"
        }
    
    # Execute command on 1C client
    result = await _execute_1c_command("get_link_of_object", {
        "object_description": validated.object_description
    }, channel=channel)

    return result


@mcp.tool()
async def find_references_to_object(
    ctx: Context,
    target_object_description: Dict[str, Any],
    search_scope: List[str],
    meta_filter: Optional[Dict[str, Any]] = None,
    limit_hits: int = 200,
    limit_per_meta: int = 20,
    timeout_budget_sec: int = 30
) -> Dict[str, Any]:
    """
    Find references to a given object across specified metadata collections.

    This tool searches for references to the target object in documents, catalogs,
    and registers. It checks all fields whose type can contain a reference to the
    target object type, then queries for actual matches.

    The search is performed in two stages:
    1. Candidate discovery: metadata traversal to find fields that can hold the target type
    2. Query execution: actual queries to find objects/records referencing the target

    Args:
        ctx: MCP Context (injected automatically)
        target_object_description: Object description from execute_query results with fields:
                                  - _objectRef: must be true
                                  - УникальныйИдентификатор: UUID string
                                  - ТипОбъекта: object type (e.g., "СправочникСсылка.Контрагенты")
                                  - Представление: string representation (optional)
        search_scope: List of search scopes to check. Valid values:
                     "documents", "catalogs", "information_registers",
                     "accumulation_registers", "accounting_registers", "calculation_registers".
        meta_filter: Optional metadata filter dict with fields:
                    - names: list of exact metadata object names (e.g., ["Документ.РеализацияТоваровУслуг"])
                    - name_mask: search mask for name/synonym (case-insensitive)
                    If names is provided, name_mask is ignored.
        limit_hits: Maximum total number of hits (default: 200, max: 10000).
        limit_per_meta: Maximum hits per metadata object (default: 20, max: 1000).
        timeout_budget_sec: Time budget in seconds for the search (default: 30, min: 5, max: 300).

    Returns:
        Dictionary with:
        - success: Boolean indicating if the request was successful
        - data: Object containing:
            - hits: Array of found references, each with:
                - found_in_meta: metadata object name (e.g., "Документ.РеализацияТоваровУслуг")
                - found_in_object: object_description of the owner (for documents/catalogs) or null (for registers)
                - record_key: dimension values (for registers only)
                - path: field path (e.g., "Контрагент" or "Товары.Номенклатура")
                - match_kind: field type (attribute, tabular_section, dimension, resource, requisite)
                - note: human-readable description
            - total_hits: number of hits found
            - candidates_checked: number of candidate fields checked
            - timeout_exceeded: true if time budget was exhausted
            - skipped_names: names from meta_filter.names that were skipped
        - error: Error message (if failed)

    Example:
        find_references_to_object(
            target_object_description={
                "_objectRef": True,
                "УникальныйИдентификатор": "ba7e5a3d-1234-5678-9abc-def012345678",
                "ТипОбъекта": "СправочникСсылка.Контрагенты",
                "Представление": "ООО Рога и Копыта"
            },
            search_scope=["documents"],
            limit_hits=10
        )
    """
    channel = _get_channel_from_context(ctx)
    logger.info(
        f"find_references_to_object on channel '{channel}': "
        f"search_scope={search_scope}, meta_filter={meta_filter}, "
        f"limit_hits={limit_hits}, limit_per_meta={limit_per_meta}, "
        f"timeout_budget_sec={timeout_budget_sec}"
    )

    # Validate parameters using Pydantic model
    try:
        validated = validate_find_references_to_object_params(
            target_object_description=target_object_description,
            search_scope=search_scope,
            meta_filter=meta_filter,
            limit_hits=limit_hits,
            limit_per_meta=limit_per_meta,
            timeout_budget_sec=timeout_budget_sec
        )
    except ValidationError as e:
        error_msg = e.errors()[0]['msg'] if e.errors() else str(e)
        logger.warning(f"find_references_to_object validation failed: {error_msg}")
        return {
            "success": False,
            "error": f"Ошибка валидации параметров: {error_msg} / Parameter validation failed: {error_msg}"
        }
    except ValueError as e:
        logger.warning(f"find_references_to_object validation failed: {e}")
        return {
            "success": False,
            "error": f"Ошибка валидации параметров: {str(e)} / Parameter validation failed: {str(e)}"
        }
    except TypeError as e:
        logger.warning(f"find_references_to_object type error: {e}")
        return {
            "success": False,
            "error": f"Ошибка типа данных: {str(e)} / Type error: {str(e)}"
        }

    # Create command for the queue with validated parameters
    # Use exclude_none=True to avoid sending null values to 1C
    params_dict = validated.model_dump(exclude_none=True)
    result = await _execute_1c_command("find_references_to_object", params_dict, channel=channel)

    return result


@mcp.tool()
async def get_access_rights(
    ctx: Context,
    metadata_object: str,
    user_name: Optional[str] = None,
    rights_filter: Optional[List[str]] = None,
    roles_filter: Optional[List[str]] = None
) -> Dict[str, Any]:
    """
    Get role permissions for a metadata object and optionally effective rights for a user.

    This tool retrieves information about what rights each role grants for the specified
    metadata object. If a user name is provided, it also calculates the effective rights
    for that user (sum of all their roles).

    IMPORTANT limitations:
    - effective_rights is "rights by sum of roles", NOT a guarantee of real access
    - RLS (Row Level Security) is NOT taken into account
    - Contextual restrictions (by organizations, departments) are NOT taken into account
    - This is a check of "what is allowed by roles", not "what the user will actually see"

    Runtime requirements:
    - Admin rights are required: AccessRight() with 3rd parameter (Role/User) requires admin rights
    - Privileged mode is forbidden: if enabled, AccessRight() always returns True, result is meaningless

    Args:
        ctx: MCP Context (injected automatically)
        metadata_object: Full metadata object name (e.g., "Справочник.Контрагенты", "Документ.РеализацияТоваровУслуг")
        user_name: Optional user name for effective rights calculation (case-insensitive search)
        rights_filter: Optional list of rights to show in result (default: all applicable rights for type)
        roles_filter: Optional list of roles to show (default: all roles with rights)

    Returns:
        Dictionary with:
        - success: Boolean indicating if the request was successful
        - data: Object containing:
            - metadata_object: full metadata object name
            - metadata_type: object type (e.g., "Справочник", "Документ", "РегистрСведений")
            - applicable_rights: array of applicable rights for this object type
            - roles: array of roles with their rights, sorted by name
            - total_roles: number of roles in result (after roles_filter)
            - roles_with_rights: number of roles that have at least one right (after rights_filter)
            - user: (if user_name provided) object with:
                - name: user name
                - full_name: user's full name (optional, may not be available)
                - roles: array of role names assigned to the user
                - effective_rights: object with right names as keys and boolean values
        - error: Error message (if failed)

    Example:
        # Get all role permissions for a catalog
        get_access_rights(metadata_object="Справочник.Контрагенты")

        # Get specific rights for a user
        get_access_rights(
            metadata_object="Справочник.Контрагенты",
            user_name="Иванов",
            rights_filter=["Чтение", "Изменение"]
        )
    """
    channel = _get_channel_from_context(ctx)
    logger.info(
        f"get_access_rights on channel '{channel}': "
        f"metadata_object={metadata_object}, user_name={user_name}, "
        f"rights_filter={rights_filter}, roles_filter={roles_filter}"
    )

    # Validate parameters using Pydantic model
    try:
        validated = validate_get_access_rights_params(
            metadata_object=metadata_object,
            user_name=user_name,
            rights_filter=rights_filter,
            roles_filter=roles_filter
        )
    except ValidationError as e:
        error_msg = e.errors()[0]['msg'] if e.errors() else str(e)
        logger.warning(f"get_access_rights validation failed: {error_msg}")
        return {
            "success": False,
            "error": f"Ошибка валидации параметров: {error_msg} / Parameter validation failed: {error_msg}"
        }
    except ValueError as e:
        logger.warning(f"get_access_rights validation failed: {e}")
        return {
            "success": False,
            "error": f"Ошибка валидации параметров: {str(e)} / Parameter validation failed: {str(e)}"
        }
    except TypeError as e:
        logger.warning(f"get_access_rights type error: {e}")
        return {
            "success": False,
            "error": f"Ошибка типа данных: {str(e)} / Type error: {str(e)}"
        }

    # Create command for the queue with validated parameters
    params_dict = validated.model_dump(exclude_none=True)
    result = await _execute_1c_command("get_access_rights", params_dict, channel=channel)

    return result


@mcp.tool()
async def get_bsl_syntax_help(
    ctx: Context,
    keywords: List[str],
    match: Literal["all", "any"] = "all",
    limit: int = 100,
    offset: int = 0,
    content_page: int = 1,
) -> Dict[str, Any]:
    """
    Get syntax reference for 1C BSL language.

    Search by keywords to find built-in functions, methods, types and language constructs.
    Returns candidates (unique breadcrumb paths) and Markdown content when exactly one breadcrumb matches.
    If the single match is a navigation section (no content, has sub-topics), returns its sub-topics as candidates instead.
    Candidate paths (e.g. "Массив/Методы/Найти") and Markdown link targets from content (format: [Title](topic:Path)) can be used as keywords for exact lookup — pass the full string including the topic: prefix as-is.
    When searching for members of a type, include "Методы", "Свойства", or "Конструкторы" in keywords.
    Supports pagination via limit/offset. If has_more is true, call again with offset += limit.
    When content is returned, it may be paginated.
    If content_has_more is true, call again with content_page + 1 to get the next page.

    Args:
        keywords: List of search keywords, or a single candidate path / link from content for exact lookup
        match: "all" (default) — all keywords must match; "any" — any keyword matches
        limit: Maximum number of candidates to return (1–300, default 100)
        offset: Number of candidates to skip for pagination (default 0)
        content_page: Page number of content to return (1-based, default 1)

    Returns:
        data.candidates: paged slice of matching breadcrumb paths
        data.total: total number of matching candidates (before pagination)
        data.offset: the offset used for this response
        data.limit: the limit used for this response
        data.has_more: true if more candidates exist beyond this page
        data.content: Markdown text page (only when total==1 and offset==0), else null
        data.content_page: current page of content (only when content is not null)
        data.content_total_pages: total number of content pages (only when content is not null)
        data.content_has_more: true if more content pages exist (only when content is not null)

    Example:
        keywords=["Найти"]
        keywords=["Найти", "Массив"]
        keywords=["Массив/Методы/Найти"]
        keywords=["topic:Массив/Методы/Найти"]
    """
    channel = _get_channel_from_context(ctx)
    try:
        validated = GetBslSyntaxHelpParams(
            keywords=keywords, match=match, limit=limit, offset=offset, content_page=content_page
        )
    except ValidationError as e:
        return {"success": False, "error": e.errors()[0]["msg"] if e.errors() else str(e)}
    result = await _execute_1c_command(
        "get_bsl_syntax_help", validated.model_dump(), channel=channel)
    return result


@mcp.tool()
async def get_screenshot(
    ctx: Context,
    form_name: Optional[str] = None,
    scale_percent: int = 100,
    show_grid: bool = False,
    region: Optional[RegionParams] = None,
    highlight_rects: Optional[Annotated[List[HighlightRectItem], Field(max_length=20)]] = None,
    link: Optional[str] = None,
    page_name: Optional[str] = None,
) -> Union[List[Union[ImageContent, TextContent]], ImageContent, Dict[str, Any]]:
    """
    Captures the main 1C window, including open dropdowns, menus and dialogs.
    To capture an already open dropdown, omit form_name.
    With form_name or link the capture starts only after the form has had time to render
    (~1.5 s wait, activation, ~0.7 s more).
    If capture_complete is false, some visible overlays could not be captured.

    Args:
        form_name: Optional. Full 1C form name (e.g. "Справочник.Контрагенты.Форма.ФормаЭлемента").
                   If provided, opens the form (or activates it if already open), waits ~1.5 s for it
                   to render, activates the form, waits ~0.7 s more and only then captures the window.
                   The form is closed afterwards only if this request opened it; an already open form remains open.
                   Opening a form dismisses any layer that was open, so omit it when the point of the
                   screenshot is to see an open list or menu.
                   If omitted, captures the current 1C main window immediately.
                   Mutually exclusive with link.
        link: Optional. Navigation link of an existing 1C object
              (e1cib/data/<Type>.<Name>?ref=<32 hex>), e.g. returned by get_link_of_object.
              Finds an already open form of this object or opens it via a single navigation,
              then follows the same wait/activate/capture sequence as form_name.
              The form is closed afterwards only if this request opened it.
              If several forms of the same object are open, returns an ambiguity error.
              External data source links are not supported. Mutually exclusive with form_name.
        page_name: Optional. Internal name of a form page (tab) element to show before capture
                   (e.g. "ДополнительныеСведения") — not the visible tab title. Parent page
                   groups are switched as needed for nested pages. Requires form_name or link.
                   After capture, pages changed by this request are restored in an already
                   open form unless the user switched them meanwhile.
        scale_percent: Output image scale (10–200, default 100). Values above 100 produce a larger
                       image with more detail (e.g. 200 = 2× size). Values below 100 produce a smaller
                       image (e.g. 50 = half size). Grid coordinate labels always show original window
                       pixel coordinates regardless of scale.
        show_grid: If true, draws a grid on the screenshot (up to 10×10, dynamic density based
                   on image size — small regions get fewer lines or none): red lines, yellow
                   coordinate labels (px) on black background at each axis, red dots at
                   intersections. Coordinate origin (0, 0) is at the top-left corner of the
                   captured image. Grid line coordinates are also returned as text (grid_coords).
        region: Optional. Crop to a sub-region before scaling. Provide x, y (≥0), width, height (≥1)
                in original client-area pixels. Omit or pass None for full window. Returns an error
                if the region extends outside the window bounds.
        highlight_rects: Optional. List of rectangles to draw on the screenshot as numbered blue frames (3 px).
                         Each item: {x, y, width, height} in original client-area pixels, origin (0, 0) at
                         the top-left corner of the captured image (same coordinate space as grid labels).
                         Rectangles are labeled 1, 2, 3… in array order. Labels appear
                         outside above the top-right corner (inside if there is not enough space above).
                         Rectangles must not overlap — returns an error specifying which ones do.
                         Omit or pass None to draw no rectangles.

    Returns:
        Image content (PNG) on success, or error on failure.
    """
    channel = _get_channel_from_context(ctx)
    try:
        validated = GetScreenshotParams(
            form_name=form_name,
            link=link,
            page_name=page_name,
            scale_percent=scale_percent,
            show_grid=show_grid,
            region=region,
            highlight_rects=HighlightRectsParam(highlight_rects) if highlight_rects else None,
        )
    except ValidationError as e:
        return {"success": False, "error": e.errors()[0]["msg"] if e.errors() else str(e)}

    params: Dict[str, Any] = {
        "scale_percent": validated.scale_percent,
        "show_grid": validated.show_grid,
    }
    if validated.form_name is not None:
        params["form_name"] = validated.form_name
    if validated.link is not None:
        params["link"] = validated.link
    if validated.page_name is not None:
        params["page_name"] = validated.page_name
    if validated.region is not None:
        params["region"] = validated.region.model_dump()
    if validated.highlight_rects is not None and len(validated.highlight_rects.root) > 0:
        params["highlight_rects"] = validated.highlight_rects.model_dump()

    result = await _execute_1c_command(
        "get_screenshot",
        params,
        channel=channel,
    )

    # BSL returns image_base64 at the top level (not under "data"),
    # so format_tool_result in TOON mode does not touch it.
    if isinstance(result, dict) and result.get("success") and result.get("image_base64"):
        image = ImageContent(
            type="image",
            data=result["image_base64"],
            mimeType=result.get("mime_type", "image/png"),
        )
        window_rect = result.get("window_rect")
        grid_coords = result.get("grid_coords")
        overlays = result.get("overlays")
        if isinstance(window_rect, dict):
            parts: list = [image, TextContent(type="text", text=json.dumps(window_rect))]
            if isinstance(grid_coords, dict):
                parts.append(TextContent(type="text", text=json.dumps(grid_coords)))
            if overlays is not None:
                # One block, not three: completeness without the failure list is useless, and a
                # layer list without completeness does not say whether the whole frame is there.
                layers: Dict[str, Any] = {"overlays": overlays}
                if result.get("capture_complete") is not None:
                    layers["capture_complete"] = result["capture_complete"]
                if result.get("overlay_failures") is not None:
                    layers["overlay_failures"] = result["overlay_failures"]
                if result.get("foreground_window") is not None:
                    layers["foreground_window"] = result["foreground_window"]
                parts.append(TextContent(type="text", text=json.dumps(layers)))
            if "base" in result:
                parts.append(TextContent(type="text", text=json.dumps({"base": result["base"]}, ensure_ascii=False)))
            return parts
        if "base" in result:
            return [image, TextContent(type="text", text=json.dumps({"base": result["base"]}, ensure_ascii=False))]
        return image
    return result


@mcp.tool()
async def restart_1c_session(ctx: Context) -> Dict[str, Any]:
    """Restart the current 1C session — the session that executes 1C tool calls.
    A restart is typically required after updating the 1C configuration (metadata, extensions, BSL code)
    so the new session picks up the changes. The new session starts automatically with the same database
    and connection settings; anonymization state is preserved. The current session shuts down once the new one is ready.

    IMPORTANT: Do NOT call this tool on your own initiative. Only invoke it when explicitly instructed —
    either by the user directly or as a defined step in a pipeline or task specification.
    Never infer that a restart is needed and call it autonomously."""
    channel = _get_channel_from_context(ctx)
    RESTART_TIMEOUT = max(float(settings.timeout), 150.0)
    result = await _execute_1c_command("restart_1c_session", {}, channel, timeout=RESTART_TIMEOUT)
    return result


@mcp.tool()
async def close_1c_session(ctx: Context) -> Dict[str, Any]:
    """Close the current 1C session — the session that executes 1C tool calls — and return a launcher script command to start a new one.
    Use when exclusive database access is needed (e.g. updating configuration).
    Run the returned command synchronously: exit 0 means the session is ready.
    On Windows, run the command in PowerShell (not cmd.exe).
    On timeout, check whether a 1C process was started before launching another.
    On non-timeout exit 1, read the output: pre-launch errors are safe to retry after fixing the cause;
    failed startup errors close the failed new instance automatically.
    NOTE: on Linux with password auth, python3 must be available on PATH.
    IMPORTANT: Do NOT call this on your own initiative."""
    channel = _get_channel_from_context(ctx)
    CLOSE_TIMEOUT = max(float(settings.timeout), 150.0)
    result = await _execute_1c_command("close_1c_session", {}, channel, timeout=CLOSE_TIMEOUT)
    return result


if settings.anonymization_enabled:
    @mcp.tool()
    async def submit_for_deanonymization(ctx: Context, text: str) -> Dict[str, Any]:
        """
        Submit the final user-facing response for de-anonymization display.

        You MUST call this tool if, and only if, your final response to the user contains
        anonymization tokens in the form [CATEGORY-NNNNN], for example [ORG-00001],
        [PER-00042], [INN-00001].

        Call this tool exactly once, immediately before sending the final response to the user.
        Pass the complete final response text in the "text" parameter.
        Do NOT call this tool for intermediate reasoning, drafts, or raw tool outputs.

        This tool does NOT return de-anonymized text to you.
        It only confirms receipt, for example {"received": true}.
        After calling this tool, send your original final response with tokens unchanged.
        The user will see the de-anonymized version in their interface.
        """
        channel = _get_channel_from_context(ctx)
        result = await _execute_1c_command("submit_for_deanonymization", {"text": text}, channel=channel)
        return result


def _apply_anonymization_notice_to_tools() -> None:
    if not settings.anonymization_enabled:
        return
    notice = (
        "\n\nNOTE: Anonymization is enabled for this tool. "
        "Some returned values (person names, organization names, TINs, and other "
        "personal data) are replaced with anonymous tokens in the format "
        "[CATEGORY-NNNNN] (e.g. [ORG-00001], [PER-00042], [INN-00001]). "
        "Tokens are stable within the current session. "
        "Do not attempt to interpret these tokens as meaningful data. "
        "Tokens can be passed as query parameters in subsequent requests."
    )
    for tool in mcp._tool_manager.list_tools():
        if tool.name in settings.anonymization_tools:
            tool.description = (tool.description or "") + notice

_apply_anonymization_notice_to_tools()


@mcp._mcp_server.list_tools()
async def _list_channel_tools():
    from .consumer_registry import consumer_registry
    channel = _get_channel_from_context(mcp.get_context())
    owner = consumer_registry.consumers.get(channel)
    tools = await mcp.list_tools()
    if owner and owner.retired and owner.mode == 'server_host':
        return []
    if owner and not owner.retired and owner.mode == 'server_host':
        tools = [tool.model_copy(deep=True) for tool in tools if tool.name in owner.tools]
        for tool in tools:
            if tool.name == 'execute_code':
                tool.inputSchema['properties']['execution_context']['enum'] = ['server']
            if settings.anonymization_enabled and tool.name in settings.anonymization_tools:
                description = (tool.description or '').split('\n\nNOTE: Anonymization is enabled for this tool.')[0]
                tool.description = description + '\nAnonymization tokens use [CATEGORY-GENERATION-NNNNN]. Pass tokens unchanged in subsequent requests. Request fresh data after a restart; tokens from another generation are rejected.'
    return tools


def get_mcp_server() -> FastMCP:
    """
    Get the MCP server instance.
    
    Returns:
        The FastMCP server instance configured for 1C MCP Toolkit Proxy.
    """
    return mcp
