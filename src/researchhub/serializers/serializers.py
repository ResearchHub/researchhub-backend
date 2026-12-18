import rest_framework.serializers as serializers


class ModeratedDocumentStatusSerializerMixin(serializers.Serializer):
    """Read-only moderation fields, which live on the unified document.

    Mix into serializers for works (papers, posts) that surface their unified
    document's moderation state.
    """

    status = serializers.CharField(source="unified_document.status", read_only=True)
    reviewed_by = serializers.IntegerField(
        source="unified_document.reviewed_by_id", read_only=True
    )
    reviewed_date = serializers.DateTimeField(
        source="unified_document.reviewed_date", read_only=True
    )


class DynamicModelFieldSerializer(serializers.ModelSerializer):
    def __init__(self, *args, **kwargs):
        # Don't pass the '_include_fields' arg up to the superclass
        # _include_fields = kwargs.pop("_include_fields", "_all_")
        _include_fields = kwargs.pop("_include_fields", "__all__")
        # Don't pass the '_exclude_fields' arg up to the superclass
        _exclude_fields = kwargs.pop("_exclude_fields", None)
        # Don't pass the '_filter_fields' arg up to the superclass
        _filter_fields = kwargs.pop("_filter_fields", None)
        # Don't pass the '_order_fields' arg up to the superclass
        _order_fields = kwargs.pop("_order_fields", None)
        # Don't pass the '_select_related_fields' arg up to the superclass
        _select_related_fields = kwargs.pop("_select_related_fields", None)
        # Don't pass the '_prefetch_related_fields' arg up to the superclass
        _prefetch_related_fields = kwargs.pop("_prefetch_related_fields", None)

        # Read by get_field_names, which runs when `self.fields` is first built.
        self._include_field_names = (
            None
            if _include_fields is None or _include_fields == "__all__"
            else set(_include_fields)
        )
        super().__init__(*args, **kwargs)

        if _include_fields is not None and _include_fields != "__all__":
            # Drop any fields that are not specified in the `_include_fields` argument.
            allowed = set(_include_fields)
            existing = set(self.fields)
            for field_name in existing - allowed:
                self.fields.pop(field_name)

        if _exclude_fields is not None:
            existing = set(self.fields)
            if _exclude_fields == "__all__":
                for field_name in existing:
                    self.fields.pop(field_name)
            else:
                disallowed = set(_exclude_fields)
                for field_name in disallowed:
                    self.fields.pop(field_name)

    def get_field_names(self, declared_fields, info):
        """The serializer's field names, cut to ``_include_fields`` when given,
        so fields the caller left out are never built: a model with many fields
        costs far less to serialize a few of them from, which feeds do for
        every user and author on a page."""
        field_names = super().get_field_names(declared_fields, info)
        include = getattr(self, "_include_field_names", None)
        if include is None:
            return field_names
        return [name for name in field_names if name in include]
