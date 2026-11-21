import json
from typing import List


MAX_TITLE_LENGTH = 30


def title_length(title: str) -> int:
    return len(title.encode("utf-16-le")) // 2


async def constrain_titles(llm, titles: List[str], source_title: str, source_content: str) -> List[str]:
    if all(title_length(title.strip()) <= MAX_TITLE_LENGTH for title in titles):
        return [title.strip() for title in titles]

    prompt = f"""请压缩下面的标题，使每条不超过 {MAX_TITLE_LENGTH} 个字符（按 UTF-16 字符计数，和网页输入框计数一致）。

要求：保留原有事实、主体和语气，不添加数字、冲突或新结论；只修改超长标题，其他标题原样返回；标题数量和顺序必须保持不变。
来源标题：{source_title}
来源正文节选：{source_content[:2500]}
候选标题：{json.dumps(titles, ensure_ascii=False)}

只输出 JSON：{{"titles":["标题1"]}}"""
    raw = await llm.chat_completion(
        [
            {"role": "system", "content": "You edit Chinese headlines precisely. Follow the character limit and return valid JSON only."},
            {"role": "user", "content": prompt},
        ],
        temperature=0.2,
    )
    clean = raw.strip()
    if clean.startswith("```json"):
        clean = clean[7:]
    elif clean.startswith("```"):
        clean = clean[3:]
    if clean.endswith("```"):
        clean = clean[:-3]

    try:
        result = json.loads(clean.strip())
        fitted = result["titles"]
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        raise ValueError(f"标题压缩结果无法解析：{e}") from e

    if (
        not isinstance(fitted, list)
        or len(fitted) != len(titles)
        or not all(isinstance(title, str) and title.strip() for title in fitted)
        or any(title_length(title.strip()) > MAX_TITLE_LENGTH for title in fitted)
    ):
        raise ValueError(f"标题压缩后仍未满足 {MAX_TITLE_LENGTH} 字限制")
    return [title.strip() for title in fitted]
