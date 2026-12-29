from django.db.models import Case, DecimalField, F, When
from django.db.models.functions import Cast


def by_display_id(problems):
    """数字题号优先，其他题号按原文排列，确保同号时分页也稳定。"""
    numeric = Case(When(_id__regex=r"^[0-9]{1,64}$",
                        then=Cast("_id", DecimalField(max_digits=64, decimal_places=0))))
    return problems.annotate(display_number=numeric).order_by(
        F("display_number").asc(nulls_last=True), "_id", "pk")
