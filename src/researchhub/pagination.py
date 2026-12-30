from django.core.paginator import Page, Paginator
from django.utils.functional import cached_property
from rest_framework.pagination import PageNumberPagination


class FasterDjangoPaginator(Paginator):
    @cached_property
    def count(self):
        # only select 'id' for counting, much cheaper
        return self.object_list.values("id").count()


class NoCountPaginator(Paginator):
    """
    Custom paginator that doesn't perform COUNT queries.
    It reads one row past the page, in the same query, to know whether a next page
    exists.
    """

    @cached_property
    def count(self):
        # Return a large number so that validate_number accepts any page
        # This prevents the expensive COUNT(*) query
        return 9999999

    def page(self, number):
        number = self.validate_number(number)
        bottom = (number - 1) * self.per_page
        rows = list(self.object_list[bottom : bottom + self.per_page + 1])
        return LookaheadPage(
            rows[: self.per_page],
            number,
            self,
            has_next=len(rows) > self.per_page,
        )


class LookaheadPage(Page):
    """
    A page that knows whether a next page exists without a total count.
    """

    def __init__(self, object_list, number, paginator, *, has_next):
        super().__init__(object_list, number, paginator)
        self._has_next = has_next

    def has_next(self):
        return self._has_next


class MediumPageLimitPagination(PageNumberPagination):
    page_size_query_param = "page_limit"
    max_page_size = 100
    page_size = 100
