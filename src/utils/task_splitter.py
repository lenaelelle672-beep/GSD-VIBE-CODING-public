import re
from typing import List, Dict

class EpicSplitter:
    """
    大史诗到颗粒度用户故事 (User Story) 的降维打击切片器。
    后续将全面接驳真正的 LLM 模型将人类模糊指令打碎为可隔离并发的图谱节点。
    """

    @staticmethod
    def extract_project_title(epic_prompt: str) -> str:
        """从很长的一段 prompt 中提取出最靠前的主题名，供群组分类使用"""
        # 取第一句话去标点，最多不要超过 12 个字
        import re
        first_sentence = re.split(r'[，。；！\n]', epic_prompt.strip())[0].strip()

        # 将比如“1.开发一个高并发...”这种多余的序号去除
        title = re.sub(r'^\d+[\.、：\s]+', '', first_sentence)
        title = title[:15] + "..." if len(title) > 15 else title
        if not title:
            return "默认联合行动部"
        return f"项目代号: {title}"

    @staticmethod
    def split_epic_to_stories(epic_prompt: str) -> List[Dict]:
        """
        接收长任务文本，根据切分符和句号，模拟 LLM 将其降维提炼成带有 US-xxx 身份的一组列表。
        这样蜂窝引擎才能进行矩阵散列。
        """
        # 初级切分：如果用户没有明确给标号（比如 1. 2. 3. 或者分行），
        # 尝试通过简易的分点/句号特征把它炸开。

        # 匹配用户明确的 1. 2. 3. 结构
        if re.search(r'\d+\.', epic_prompt):
            raw_splits = re.split(r'\d+\.', epic_prompt)
            # 过滤掉开头因切分出来的废短文
            tasks = [t.strip() for t in raw_splits if len(t.strip()) > 5]
        else:
            # 或者通过换行/分号/长逗号去裂解它
            raw_splits = re.split(r'；|;|\n|，如果|，先|，然后', epic_prompt)
            tasks = [t.strip() for t in raw_splits if len(t.strip()) > 2]

        # 如果什么都没切出来，就作为一个单独的大核发送
        if not tasks:
            tasks = [epic_prompt.strip()]

        # 打上蜂群烙印号与工程从门
        stories = []
        proj_name = EpicSplitter.extract_project_title(epic_prompt)

        for idx, task_desc in enumerate(tasks):
            us_id = f"US-{str(idx + 1).zfill(3)}"
            stories.append({
                "id": us_id,
                "project": proj_name,
                "desc": task_desc[:120] + "..." if len(task_desc) > 120 else task_desc,
                "full_prompt": task_desc
            })

        return stories

# 测试代码
if __name__ == "__main__":
    test_str = "帮我弄一个自动化的 3D 轮播图；然后再弄一个带有悬浮框的用户卡片；最后做一个带权限隔离的登录大屏。"
    res = EpicSplitter.split_epic_to_stories(test_str)
    for r in res:
        print(f"[{r['id']}] {r['desc']}")
