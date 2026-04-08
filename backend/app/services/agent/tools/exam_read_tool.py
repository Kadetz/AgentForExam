"""
试卷读取工具：按 exam_id/题号范围读取试卷题目内容。
"""
from typing import Any, Dict, List, Optional

from app.services.agent.tool_registry import ToolDefinition, ToolParameter
from app.services.conversation_service import ConversationService
from app.services.exam.exam_storage import ExamStorage


def _summarize_selected_exams(exam_ids: List[str]) -> str:
    if not exam_ids:
        return ""
    return "、".join(exam_ids)


def _question_to_dict(q, include_options: bool, include_sub_questions: bool) -> Dict[str, Any]:
    item = {
        "question_id": q.id,
        "index": q.index,
        "type": q.type,
        "score": q.score,
        "content": q.content,
    }
    if include_options:
        item["options"] = q.options
    if include_sub_questions and q.sub_questions:
        item["sub_questions"] = [
            _question_to_dict(sq, include_options, include_sub_questions)
            for sq in q.sub_questions
        ]
    return item


def _questions_to_text(questions: List[Dict[str, Any]]) -> str:
    lines: List[str] = []
    for q in questions:
        header = f"Q{q.get('index')} ({q.get('type')})"
        if q.get("score") is not None:
            header += f" score={q.get('score')}"
        if q.get("question_id"):
            header += f" id={q.get('question_id')}"
        lines.append(header)
        content = (q.get("content") or "").strip()
        if content:
            lines.append(content)
        options = q.get("options") or []
        if options:
            lines.append("Options:")
            for i, opt in enumerate(options, 1):
                opt_text = (opt or "").strip()
                if opt_text:
                    lines.append(f"{i}. {opt_text}")
        sub_questions = q.get("sub_questions") or []
        if sub_questions:
            lines.append("Sub-questions:")
            for sq in sub_questions:
                sq_header = f"- Q{sq.get('index')} ({sq.get('type')})"
                if sq.get("question_id"):
                    sq_header += f" id={sq.get('question_id')}"
                lines.append(sq_header)
                sq_content = (sq.get("content") or "").strip()
                if sq_content:
                    lines.append(sq_content)
        lines.append("")
    return "\n".join(lines).strip()


async def read_exam_handler(
    conversation_id: str,
    exam_id: Optional[str] = None,
    question_id: Optional[str] = None,
    start_index: Optional[int] = None,
    end_index: Optional[int] = None,
    max_questions: int = 10,
    include_options: bool = True,
    include_sub_questions: bool = True,
) -> Dict[str, Any]:
    """
    读取试卷题目内容：
    - 优先按 question_id 精确读取；
    - 否则按题号范围 [start_index, end_index] 读取；
    - 若范围未指定，返回前 max_questions 道。
    """
    try:
        conv = ConversationService().get_conversation(conversation_id)
        selected_exam_ids = (conv or {}).get("selected_exam_ids") or []
        is_exam_analysis = (conv or {}).get("conversation_type") == "exam_analysis"

        if not exam_id:
            if len(selected_exam_ids) == 1:
                exam_id = selected_exam_ids[0]
            elif is_exam_analysis and len(selected_exam_ids) > 1:
                return {
                    "status": "error",
                    "message": "当前对话选择了多份试卷，请提供 exam_id 以明确要读取哪一份。",
                    "selected_exam_ids": selected_exam_ids,
                }
            else:
                return {
                    "status": "error",
                    "message": "请提供 exam_id。",
                }

        if is_exam_analysis and selected_exam_ids and exam_id not in selected_exam_ids:
            return {
                "status": "error",
                "message": "该 exam_id 不在当前对话选择的试卷范围内。",
                "selected_exam_ids": selected_exam_ids,
            }

        storage = ExamStorage()
        status_info = storage.get_exam_status(exam_id)
        if not status_info:
            return {
                "status": "error",
                "message": f"试卷不存在: {exam_id}",
            }
        if status_info.get("status") != "completed":
            return {
                "status": "error",
                "message": f"试卷尚未解析完成，当前状态: {status_info.get('status')}",
                "exam_id": exam_id,
            }

        exam = storage.get_exam(exam_id)
        if not exam:
            return {
                "status": "error",
                "message": f"试卷解析结果缺失: {exam_id}",
                "exam_id": exam_id,
            }

        questions = exam.questions or []
        filtered: List[Any]

        if question_id:
            filtered = [q for q in questions if q.id == question_id]
            if not filtered:
                return {
                    "status": "error",
                    "message": f"未找到题目: {question_id}",
                    "exam_id": exam_id,
                }
        else:
            if start_index is not None or end_index is not None:
                if start_index is None:
                    start_index = 1
                if end_index is None:
                    end_index = start_index
                start_index = int(start_index)
                end_index = int(end_index)
                if start_index < 1 or end_index < 1 or start_index > end_index:
                    return {
                        "status": "error",
                        "message": "题号范围不合法，请检查 start_index / end_index。",
                    }
                filtered = [q for q in questions if start_index <= q.index <= end_index]
            else:
                filtered = questions[: max(1, int(max_questions or 1))]

        truncated = False
        if question_id is None and max_questions and len(filtered) > max_questions:
            filtered = filtered[: max_questions]
            truncated = True

        payload = [
            _question_to_dict(q, include_options, include_sub_questions)
            for q in filtered
        ]

        content_text = _questions_to_text(payload)
        return {
            "status": "success",
            "message": "",
            "exam": {
                "exam_id": exam.id,
                "title": exam.title,
                "year": exam.year,
                "subject": exam.subject,
                "question_count": len(exam.questions or []),
            },
            "questions": payload,
            "content": content_text,
            "truncated": truncated,
        }
    except Exception as e:
        return {"status": "error", "message": f"读取试卷失败: {str(e)}"}


READ_EXAM_TOOL = ToolDefinition(
    name="read_exam",
    description=(
        "读取试卷题目内容。优先提供 exam_id；若当前对话只选择了一份试卷，可省略 exam_id。"
        "可通过 question_id 精确读取，或通过 start_index/end_index 按题号范围读取。"
    ),
    parameters={
        "conversation_id": ToolParameter(type="string", description="对话ID", required=True),
        "exam_id": ToolParameter(type="string", description="试卷ID（exam_id）", required=False),
        "question_id": ToolParameter(type="string", description="题目ID（如 2022-Q1）", required=False),
        "start_index": ToolParameter(type="number", description="起始题号（1-based）", required=False),
        "end_index": ToolParameter(type="number", description="结束题号（1-based）", required=False),
        "max_questions": ToolParameter(type="number", description="默认返回的最大题目数", required=False, default=10),
        "include_options": ToolParameter(type="boolean", description="是否返回选项", required=False, default=True),
        "include_sub_questions": ToolParameter(type="boolean", description="是否返回子题", required=False, default=True),
    },
    handler=read_exam_handler,
    category="exam",
    rate_limit=30,
)
