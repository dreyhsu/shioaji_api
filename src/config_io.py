"""Typed INI configuration with explicit legacy JSON input compatibility.

[settings] contains root values; dotted sections contain nested dictionaries.
Numbered sections (for example [profit_lock_tiers.0]) represent ordered rows.
Indented multiline values represent scalar lists. State/API JSON is unrelated.
"""
from configparser import ConfigParser, Error as IniError
import json
from pathlib import Path


def _scalar(value):
    value = value.strip()
    try:
        result = json.loads(value)
    except ValueError:
        return value
    if isinstance(result, dict) or (isinstance(result, list) and result):
        raise ValueError('INI 結構請使用區段或縮排清單，不可內嵌 JSON 物件或陣列')
    return result


def _materialize(value):
    if not isinstance(value, dict):
        return value
    if value and all(key.isdecimal() for key in value):
        keys = sorted(value, key=int)
        if keys != [str(index) for index in range(len(keys))]:
            raise ValueError('INI 清單區段必須從 0 開始連續編號')
        return [_materialize(value[key]) for key in keys]
    if any(key.isdecimal() for key in value):
        raise ValueError('INI 同一區段不可混用清單編號與欄位名稱')
    return {key: _materialize(item) for key, item in value.items()}


def _hook(value, object_hook):
    if isinstance(value, list):
        return [_hook(item, object_hook) for item in value]
    if isinstance(value, dict):
        return object_hook({key: _hook(item, object_hook) for key, item in value.items()})
    return value


def loads_config(text, path, *, object_hook=None):
    """Parse once so a reload batch cannot mix two versions of a file."""
    if Path(path).suffix.lower() != '.ini':
        return json.loads(text.lstrip('\ufeff'), object_hook=object_hook)
    parser = ConfigParser(interpolation=None, strict=True, empty_lines_in_values=False)
    parser.optionxform = str
    try:
        parser.read_string(text.lstrip('\ufeff'))
        if parser.defaults():
            raise ValueError('INI 不接受 DEFAULT 繼承，請明確填寫各區段')
        if not parser.sections():
            raise ValueError('INI 至少需要一個設定區段')
        root = {}
        for section in parser.sections():
            parts = [] if section == 'settings' else section.split('.')
            if any(not part or part.strip() != part for part in parts):
                raise ValueError('INI 區段名稱不可為空或包含首尾空白')
            node = root
            for part in parts:
                node = node.setdefault(part, {})
                if not isinstance(node, dict):
                    raise ValueError('INI 區段與數值重複定義')
            for key, value in parser.items(section):
                if key in node or '.' in key or not key:
                    raise ValueError('INI 欄位重複或名稱無效')
                node[key] = ([_scalar(line) for line in value.splitlines() if line.strip()]
                             if '\n' in value else _scalar(value))
        result = _materialize(root)
        return _hook(result, object_hook) if object_hook else result
    except IniError as error:
        # Dynamic risk/alert readers already retain prior values on ValueError.
        raise ValueError('INI 格式錯誤') from error


def read_config(path, *, object_hook=None):
    return loads_config(Path(path).read_text(encoding='utf-8-sig'), path,
                        object_hook=object_hook)


def _format_scalar(value):
    if value is None or isinstance(value, (bool, int, float)):
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    if not isinstance(value, str):
        raise ValueError('INI 僅接受文字、數值、布林、null、字典與清單')
    # Quote ambiguous strings, leading/trailing whitespace and multiline text.
    if not value or value != value.strip() or '\n' in value or '\r' in value or value.startswith(('#', ';')):
        return json.dumps(value, ensure_ascii=False)
    try:
        parsed = _scalar(value)
    except ValueError:
        return json.dumps(value, ensure_ascii=False)
    return value if isinstance(parsed, str) and parsed == value else json.dumps(value, ensure_ascii=False)


def dumps_config(document, *, header='本檔使用 UTF-8；修改設定前請參閱 doc/configuration_ini.md。', comments=None):
    """Serialize real INI sections, preserving numeric/bool/string/list types."""
    if not isinstance(document, dict):
        raise ValueError('INI 最上層必須是設定物件')
    comments = comments or {}
    lines = ['; ' + line for line in header.splitlines()]

    def note(path):
        message = comments.get(path)
        if message:
            lines.extend('; ' + line for line in message.splitlines())

    def section(data, path=()):
        lines.append('')
        note('.'.join(path))
        lines.append('[' + ('.'.join(path) if path else 'settings') + ']')
        children = []
        for key, value in data.items():
            if key == '_comment' or key.startswith('_comment_') or key in {
                    '_telegram_enabled_comment', '_utc_offset_comment'}:
                continue
            if not key or '.' in key or any(char in key for char in '\n\r=[]'):
                raise ValueError('INI 欄位名稱無效')
            child = (*path, key)
            if isinstance(value, dict) or (isinstance(value, list) and value and isinstance(value[0], dict)):
                children.append((child, value))
                continue
            note('.'.join(child))
            if isinstance(value, list):
                if any(isinstance(item, (dict, list)) for item in value):
                    raise ValueError('INI 清單不可混用物件與純量')
                if value:
                    lines.append(key + ' =')
                    lines.extend('    ' + _format_scalar(item) for item in value)
                else:
                    lines.append(key + ' = []')
            else:
                lines.append(key + ' = ' + _format_scalar(value))
        for child, value in children:
            if isinstance(value, dict):
                section(value, child)
            else:
                for index, row in enumerate(value):
                    if not isinstance(row, dict):
                        raise ValueError('INI 清單不可混用物件與純量')
                    section(row, (*child, str(index)))

    section(document)
    return '\n'.join(lines) + '\n'
