"""Yudao's current-turn wording policy for Skill write availability.

This is an application convention, not write authorization. Every admitted Skill
operation still needs the ordinary effect projection and fresh user approval.
"""
from dataclasses import dataclass
import re


_DRAFT = re.compile(
    r"先填|只填|预填|填好|填上|填成|填一下|草稿|准备给|"
    r"留空.{0,12}?(?:不填|待补|再填|空着|留给我)|"
    r"(?:不(?:要|用|必|需要|能|得|许)?|无(?:需|须)|(?<!分)(?<!特)别|请勿|切勿|暂不)"
    r"(?:再|直接|立即|马上|现在|就)?(?:提交|保存)"
    r"|(?:(?<![帮替给为])我(?:来|再|自己(?:来|再)?)|由我(?:来|再)?|自己(?:来|再)?)(?:提交|保存)"
)
_COMMIT_AFTER_DRAFT = re.compile(
    r"(?:先填|预填|填好|填上|填成|草稿).{0,80}?"
    r"(?:再|然后|随后|接着|并|之后|后)+(?:由你|帮我|替我|直接|立即|马上|现在|就)*(?:提交|保存)"
)
_DEFERRED_USER_SUBMIT = re.compile(
    r"回头|以后|稍后|晚点|待会|等.{0,12}?(?:补|填|核对|确认)|"
    r"补(?:上|齐|完|全)[^，。；！？?\n]{0,12}?(?:后|再)(?:提交|保存)|留空"
)
_EXPLICIT_ASSISTANT_SUBMIT = re.compile(r"(?:由你|帮我|替我)(?:直接|立即|马上|现在|就)*(?:提交|保存)")
_SAVE = re.compile(
    r"新建|新增|创建|添加|开一张|改成|改为|换成|更换|调成|设为|清空|记一条|补条|记好|"
    r"写一条跟进|审批|审核|删除|关闭|启用|停用|分配|领取|放入公海|提交|保存"
)
_NEGATIVE_PREFIX = re.compile(r"(?:不(?:要|用|必|需要)?|别|请勿|切勿|无(?:需|须)|暂不)$")
_QUESTION_PREFIX = re.compile(r"(?:怎么|如何|怎样|能否|能不能|是否|为什么|几个|多少)$")
_DRAFT_FOLLOWUP = re.compile(r"改|调|填|补|清空|换|设为|加上|删掉")
_DRAFT_STATUS_SUFFIX = re.compile(r"状态|[)）、，,]")
_DRAFT_RECORD_NOUN = re.compile(r"^(?:单|单据|工单|维修单|订单|合同|凭证|申请|记录|报价单|采购单|销售单|报销单|入库单|出库单)")
_DRAFT_RECORD_PREFIX = re.compile(r"(?:存为|保存为|存成|保存成|这张|该|这条|这个|那张|那条|本张|本条)$")
_IN_FORM_EDIT = re.compile(r"(?:在|打开).{0,40}?(?:编辑|修改)?表单(?:里|中|内)?.{0,80}?(?:改|填|调|设)")
_EXPLICIT_SAVE = re.compile(r"提交|保存")
_FORM_QUESTION = re.compile(r"^(?:怎么|如何|怎样|能否|能不能|是否|为什么)|[？?]$")
_READ_QUERY_CUE = re.compile(
    r"^(?:查|查询|查一下|查下|查看|统计|列出|汇总|核对|看下|看一下|看看)|[?？]$|有哪些|有多少|有几|是多少|是谁|是什么|各有几"
)
_APPROVE_NOUN_SUFFIX = re.compile(
    r"通过(?:的|状态|时间|日期|人|率|数|量|单据|记录|凭证|合同|订单|申请|报销|流程|且|和|与|、|，|,)"
)


@dataclass(frozen=True)
class WriteIntent:
    mode: str
    phrase: str = ""


def classify_write_intent(text: str, *, prior_draft: bool = False) -> WriteIntent:
    """Return draft, save, or neutral; ambiguity never grants write authority."""
    compact = re.sub(r"\s+", "", text or "")
    draft = next((match for match in _DRAFT.finditer(compact)
                  if match.group() != "草稿" or not (
                      compact[max(0, match.start() - 1):match.start()] in {"(", "（"}
                      or _DRAFT_STATUS_SUFFIX.match(compact[match.end():])
                      or _DRAFT_RECORD_NOUN.match(compact[match.end():])
                      or _DRAFT_RECORD_PREFIX.search(compact[:match.start()]))), None)
    commit = _COMMIT_AFTER_DRAFT.search(compact)
    if commit and _DEFERRED_USER_SUBMIT.search(compact) and not _EXPLICIT_ASSISTANT_SUBMIT.search(compact):
        commit = None
    if draft and not commit:
        return WriteIntent("draft", draft.group())
    # Editing *inside a form* names a transient result. A separate, explicit
    # request to save still takes the normal one-use approval path.
    if (_IN_FORM_EDIT.search(compact) and not _EXPLICIT_SAVE.search(compact)
            and not _FORM_QUESTION.search(compact)):
        return WriteIntent("draft", "表单内修改")
    if (prior_draft and _DRAFT_FOLLOWUP.search(compact)
            and not re.search(r"提交|保存|新建|新增|创建", compact)):
        return WriteIntent("draft", "沿用上一轮草稿")
    for match in _SAVE.finditer(compact):
        prefix = compact[max(0, match.start() - 4):match.start()]
        suffix = compact[match.end():match.end() + 6]
        if (_NEGATIVE_PREFIX.search(prefix) or _QUESTION_PREFIX.search(prefix)
                or match.group() in {"换成", "更换"} and (
                    prefix.endswith(("已", "已经", "可以", "能否"))
                    or re.match(r"(?:后|过|了?(?:吗|么))", suffix))
                or match.group() in {"提交", "保存"} and (
                    prefix.endswith(("已", "未", "没", "待"))
                    or re.match(r"(?:的|状态|人|时间|日期|后|了?(?:几|多少|哪些))", suffix))
                or match.group() in {"新建", "新增", "创建"} and (
                    prefix.endswith("打开") or re.match(r"时间|日期|了?(?:几|多少|哪些|什么)", suffix))
                or match.group() in {"删除", "分配", "领取"} and (
                    prefix.endswith(("已", "已经", "未", "尚未", "待"))
                    or re.match(r"(?:的|状态|人|时间|日期|记录|了?(?:几|多少|哪些))", suffix))
                or match.group() in {"关闭", "启用", "停用"} and (
                    prefix.endswith(("已", "已经", "未", "尚未", "待", "免"))
                    or re.match(r"(?:的|状态|中|原因|时间|日期|后|[（(]草稿[)）]|了?吗|了?么|了吗|吗|么)", suffix))
                or match.group() in {"审核", "审批"} and (
                    prefix.endswith(("已", "已经", "未", "尚未", "待", "免"))
                    or re.match(
                        r"(?:的|状态|中|人|员|时间|日期|流|流程|节点|结果|记录|意见|后|不通过|拒绝|驳回|[（(]草稿[)）]|了?吗|了?么|了吗|吗|么)",
                        suffix,
                    )
                    or _APPROVE_NOUN_SUFFIX.match(suffix)
                    or (suffix.startswith("通过") and _READ_QUERY_CUE.search(compact)
                        and not re.search(r"把|将|帮我?|替我?|请给我?|予以", compact[:match.start()])))):
            continue
        return WriteIntent("save", match.group())
    return WriteIntent("neutral")


def preceding_draft_handoff(turns) -> bool:
    """Only a completed form handoff carries draft intent into the next turn."""
    active = False
    for turn in turns or ():
        active = (turn.get("status") == "finished"
                  and "请检查表单" in str(turn.get("assistant") or "")
                  and classify_write_intent(str(turn.get("user") or ""),
                                            prior_draft=active).mode == "draft")
    return active
