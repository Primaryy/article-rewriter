import json
from typing import List


MAX_TITLE_LENGTH = 30


def title_length(title: str) -> int:
    return len(title.encode("utf-16-le")) // 2


async def constrain_titles(llm, titles: List[str], source_title: str, source_content: str) -> List[str]:
    if all(title_length(title.strip()) <= MAX_TITLE_LENGTH for title in titles):
        return [title.strip() for title in titles]

    prompt = f"""你是中文头条号主标题精修编辑。请在不损伤阅读冲击力的前提下，将超长标题压缩至不超过 {MAX_TITLE_LENGTH} 个 UTF-16 字符（与前端输入框统计规则完全一致）。

【压缩准则】：
1. 只重写超过 {MAX_TITLE_LENGTH} 字符的标题；原本已达标的标题原样返回，数组数量和顺序严禁变动。
2. 保留核心主体、关键数字、悬念钩子与原本语气，优先删减冗余定语、副词或铺垫词，**严禁直接半截截断**或停在“的/了/竟/关于”等残缺虚词上，也不得以“...”收尾。
3. 保留多条备选标题之间原本的角度差异（勿把三条改同义重复）；不得新增原文没有的数字、冲突或结论。
来源标题：{source_title}
来源正文节选：{source_content[:2500]}
候选标题：{json.dumps(titles, ensure_ascii=False)}

只输出合法 JSON，不要代码围栏：{{"titles":["标题1"]}}"""
    raw = await llm.chat_completion(
        [
            {"role": "system", "content": "You edit Chinese headlines with precision. Keep hooks intact, obey the strict UTF-16 length cap, and return valid JSON only."},
            {"role": "user", "content": prompt},
        ],
        temperature=0.15,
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
