# Copyright (c) ModelScope Contributors. All rights reserved.
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class FirecrawlSearchRequest:
    """Firecrawl POST /v2/search body.

    See https://docs.firecrawl.dev/api-reference/endpoint/search
    """

    query: str
    num_results: int = 5
    categories: Optional[List[str]] = None

    def to_api_body(self) -> Dict[str, Any]:
        try:
            limit = int(self.num_results)
        except (TypeError, ValueError):
            limit = 5
        body: Dict[str, Any] = {
            'query': self.query,
            'limit': max(1, min(100, limit)),
            'scrapeOptions': {
                'formats': [{
                    'type': 'markdown'
                }]
            },
        }
        if self.categories:
            body['categories'] = list(self.categories)
        return body

    def to_dict(self) -> Dict[str, Any]:
        return self.to_api_body()

    def to_json(self) -> str:
        import json
        return json.dumps(self.to_dict(), ensure_ascii=False)


@dataclass
class FirecrawlSearchResult:
    """Parsed Firecrawl /v2/search JSON."""

    query: str
    arguments: Dict[str, Any] = field(default_factory=dict)
    response: Dict[str, Any] = field(default_factory=dict)

    def to_list(self) -> List[Dict[str, Any]]:
        if not self.response:
            return []
        data = self.response.get('data')
        if isinstance(data, dict):
            web = data.get('web') or []
        else:
            web = self.response.get('web') or []
        rows: List[Dict[str, Any]] = []
        for item in web:
            if not isinstance(item, dict):
                continue
            url = item.get('url') or ''
            title = item.get('title') or ''
            description = (item.get('description') or '').strip()
            markdown = (item.get('markdown') or '').strip()
            content = markdown or description
            rows.append({
                'url': url,
                'id': url,
                'title': title,
                'highlights': None,
                'highlight_scores': None,
                'summary': description,
                'markdown': markdown or None,
                'content': content,
                'fetch_success': bool(markdown),
                'score': item.get('score'),
            })
        return rows
