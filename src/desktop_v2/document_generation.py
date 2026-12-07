"""Publish SQLite-v2 monthly documents and seal their document-run history."""

from __future__ import annotations

from .user_messages import user_error
from src.services.lunch_schedule_exclusions import lunch_schedule_exclusion_lines


import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from PySide6.QtWidgets import QMessageBox, QWidget

from src.core.settings import SettingsManager, get_settings
from src.domain.documents import (
    DocumentKind,
    DocumentRun,
)
from src.domain.document_templates import (
    DocumentTemplateProfile,
    require_document_template_setting,
    document_template_setting_from_snapshot,
)
from src.domain.revisions import RevisionActor
from src.domain.roster import RosterSnapshot
from src.domain.export_security import require_export_password_setting
from src.excel.publication import WorkbookPublicationResult
from src.generators.confirm_generator import make_confirm_publication
from src.generators.invoice_generator import make_invoice_publication
from src.generators.report_generator import make_report_publication
from src.generators.happy_delivery_report import make_happy_report_publication, HAPPY_REPORT_RENDER_VERSION
from src.services.happy_delivery_report import prepare_happy_report_data
from src.generators.substitute_generator import make_substitute_publication, SUBSTITUTE_RENDER_CONTRACT_VERSION
from src.services.sqlite_delivery_substitute_service import prepare_delivery_substitute_data
from src.domain.delivery_substitute import SubstituteColumn
from src.domain.invoice_settings import invoice_settings_from_snapshot
from .ledger_reader import load_revision_chain
from src.services.sqlite_delivery_report_service import (
    prepare_delivery_report_data,
)
from src.services.document_column_mappings import (
    confirmation_default_mapping,
    effective_mapping,
    effective_fallbacks,
    invoice_default_mapping,
    load_mapping_overrides,
    load_mapping_fallbacks,
    mapping_setting_from_snapshot,
)
from src.services.sqlite_document_service import (
    HouseholdServiceDatesError,
    prepare_monthly_document_data,
)
from src.storage.database_session import (
    AutomaticBackupResult,
    DatabaseSession,
)

from .document_completion import GeneratedDocumentResult
from .document_hub import DocumentAction
from .document_output import (
    DocumentOutputSelection,
    next_available_document_output,
)
from .document_template import (
    DocumentTemplateChangeStatus,
    DocumentTemplateController,
)
from .import_controller import current_windows_actor
from .startup_loading import run_progress_task


DOCUMENT_RENDER_CONTRACT_VERSION = 1


def _lunch_exclusion_notice(manifest):
    lines = lunch_schedule_exclusion_lines(manifest)
    return ("\n학교 일정이 없는 학교·날짜의 중식을 제외했습니다. 학교 일정을 등록한 뒤 다시 만들어주세요.\n"
            + "\n".join(lines)) if lines else ""


class DocumentGenerationStatus(StrEnum):
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class DocumentGenerationOutcome:
    status: DocumentGenerationStatus
    result: GeneratedDocumentResult | None = None
    roster: RosterSnapshot | None = None
    backup_result: AutomaticBackupResult | None = None
    template_warning: str | None = None

    @property
    def completed(self) -> bool:
        return self.status is DocumentGenerationStatus.COMPLETED


class _DocumentGenerationError(Exception):
    """Data-only failure carrying the last loaded roster back to the UI."""

    def __init__(
        self, message: str, roster: RosterSnapshot | None,
        *, person_id: UUID | None = None,
    ) -> None:
        super().__init__(message)
        self.roster = roster
        self.person_id = person_id


class DocumentGenerationController:
    """One guarded boundary from reviewed inputs to an immutable output run."""

    def __init__(
        self,
        session: DatabaseSession,
        *,
        template_controller_type=DocumentTemplateController,
        settings: SettingsManager | None = None,
        message_box=QMessageBox,
        actor_provider: Callable[[], RevisionActor] | None = None,
        generated_at_provider: Callable[[], datetime] | None = None,
        run_id_factory: Callable[[], UUID] = uuid4,
        invoice_writer=make_invoice_publication,
        confirmation_writer=make_confirm_publication,
        report_writer=make_report_publication,
        happy_report_writer=make_happy_report_publication,
        substitute_writer=make_substitute_publication,
    ) -> None:
        if not isinstance(session, DatabaseSession):
            raise TypeError("session은 DatabaseSession이어야 합니다.")
        self._session = session
        self._template_controller_type = template_controller_type
        self._settings = settings or get_settings()
        self._message_box = message_box
        self._actor_provider = actor_provider or current_windows_actor
        self._generated_at_provider = generated_at_provider or _utc_now
        self._run_id_factory = run_id_factory
        self._invoice_writer = invoice_writer
        self._confirmation_writer = confirmation_writer
        self._report_writer = report_writer
        self._happy_report_writer = happy_report_writer
        self._substitute_writer = substitute_writer

    def run(
        self,
        selection: DocumentOutputSelection,
        parent: QWidget | None = None,
    ) -> DocumentGenerationOutcome:
        if not isinstance(selection, DocumentOutputSelection):
            raise TypeError("selection은 DocumentOutputSelection이어야 합니다.")
        action = selection.document.period.action
        if action not in (
            DocumentAction.INVOICE,
            DocumentAction.CONFIRMATION,
            DocumentAction.DELIVERY_REPORT,
            DocumentAction.DELIVERY_SUBSTITUTE,
        ):
            self._message_box.information(
                parent,
                f"{action.label} 연결 준비 중",
                "현재 단계에서는 청구서, 확인서와 일일식수를 만들 수 있습니다.",
            )
            return DocumentGenerationOutcome(DocumentGenerationStatus.FAILED)

        if action in (DocumentAction.INVOICE, DocumentAction.CONFIRMATION):
            template_outcome = self._template_controller_type(
                self._session
            ).ensure_configured(parent)
            if not template_outcome.completed:
                status = (
                    DocumentGenerationStatus.CANCELLED
                    if template_outcome.status
                    is DocumentTemplateChangeStatus.CANCELLED
                    else DocumentGenerationStatus.FAILED
                )
                return DocumentGenerationOutcome(status)

        try:
            outcome = run_progress_task(
                lambda: self._generate(selection),
                title=f"{action.label}를 만드는 중입니다",
                message="급식 내역으로 Excel 파일을 만들고 있습니다. 파일 확인과 자동 백업이 끝나면 알려드립니다.",
                parent=parent,
            )
        except _DocumentGenerationError as error:
            detail = user_error(error)
            if error.person_id is not None:
                period = selection.document.period
                model = getattr(parent, "table_model", None)
                row = next((
                    index + 1 for index in range(model.rowCount())
                    if model.person_at(index).person_id == error.person_id
                ), None) if model is not None else None
                location = (
                    f"현재 화면 명단: {row}행 (현재 검색·필터·정렬 기준)"
                    if row is not None else
                    "현재 화면 명단 행: 확인할 수 없습니다. 현재 화면에 대상자가 없거나 명단이 열려 있지 않습니다."
                )
                detail = (
                    f"문서 원본 변경번호: {period.source.display_code}\n"
                    f"문서 기간: {period.starts_on.isoformat()} ~ {period.ends_on.isoformat()}\n"
                    f"{location}\n"
                    "원본 Excel 행·열 번호는 저장된 자료에서 확인할 수 없습니다.\n\n"
                    + detail
                )
            self._message_box.critical(
                parent, f"{action.label}를 만들지 못했습니다",
                "파일과 문서 이력을 완료하지 않았습니다. 입력 자료와 설정을 확인해주세요.\n\n" + detail,
            )
            return DocumentGenerationOutcome(DocumentGenerationStatus.FAILED, roster=error.roster)
        if outcome.template_warning:
            self._message_box.warning(parent, "배송목록 이전 정상 양식 사용", outcome.template_warning)
        if outcome.backup_result.warning_required:
            self._message_box.warning(
                parent, f"{action.label}는 만들었지만 자동 백업에 실패했습니다",
                "파일과 문서 생성 이력은 정상 저장되었습니다. 백업 폴더를 확인해주세요.\n\n"
                + user_error(outcome.backup_result.error),
            )
        return outcome

    def _generate(self, selection: DocumentOutputSelection) -> DocumentGenerationOutcome:
        """Read, calculate, publish, verify and seal without accessing Qt widgets."""
        action = selection.document.period.action
        publication: WorkbookPublicationResult | None = None
        refreshed: DocumentOutputSelection | None = None
        current_roster = None
        template_temp = None
        template_resolution = None
        try:
            current_roster = self._session.database.current_roster()
            if current_roster is None:
                raise ValueError("현재 명단을 찾을 수 없습니다.")
            current_snapshot = self._session.database.snapshot(
                current_roster.revision_id
            )
            password_setting = (
                None if action is DocumentAction.DELIVERY_REPORT
                else require_export_password_setting(current_snapshot)
            )
            template_setting = (
                require_document_template_setting(current_snapshot)
                if action in (DocumentAction.INVOICE, DocumentAction.CONFIRMATION)
                else document_template_setting_from_snapshot(current_snapshot)
            )

            happy_report = (action is DocumentAction.DELIVERY_REPORT and template_setting is not None
                            and template_setting.profile is DocumentTemplateProfile.HAPPY_LUNCHBOX)
            period = selection.document.period
            source_snapshot = self._session.database.snapshot(
                period.source.revision_id
            )
            if action is DocumentAction.DELIVERY_SUBSTITUTE:
                if selection.document.substitute_options is None:
                    raise ValueError("배송대타 담당자와 출력 설정을 선택해주세요.")
                options = selection.document.substitute_options
                prepared = prepare_delivery_substitute_data(
                    source_snapshot, period.starts_on, selection.document.meals[0],
                    mapping_snapshot=current_snapshot,
                    columns=tuple(SubstituteColumn(key, label) for key, label in options.column_labels.items()) or None,
                    fallbacks=None if options.fallbacks is None else dict(options.fallbacks),
                    include_breakfast=len(selection.document.meals) > 1,
                )
                try:
                    prepared.selected_rows(selection.document.substitute_options)
                except ValueError as error:
                    notice = _lunch_exclusion_notice(prepared.calculation_manifest)
                    if notice:
                        raise ValueError(user_error(error) + notice) from error
                    raise
            elif action is DocumentAction.DELIVERY_REPORT:
                prepare_report = prepare_happy_report_data if happy_report else prepare_delivery_report_data
                history_args = {}
                if happy_report:
                    history_args["revisions"] = load_revision_chain(self._session.database, source_snapshot.revision_id)
                prepared = prepare_report(
                    source_snapshot,
                    period.starts_on,
                    period.ends_on,
                    selection.document.meals,
                    delivery_forms=selection.document.delivery_forms,
                    remark_options=selection.document.remark_options,
                    mapping_snapshot=current_snapshot,
                    **history_args,
                )
                if not prepared.reports:
                    raise ValueError(
                        "선택한 기간·식종에 실제 배송할 대상이 없습니다."
                        + _lunch_exclusion_notice(prepared.calculation_manifest)
                    )
            else:
                assert template_setting is not None
                prepared = prepare_monthly_document_data(
                    source_snapshot,
                    period.starts_on,
                    period.ends_on,
                    selection.document.meals,
                    revisions=load_revision_chain(self._session.database, source_snapshot.revision_id),
                    template_profile=template_setting.profile,
                )
                if not prepared.batch.deliveries:
                    raise ValueError(
                        "선택한 기간·식종에 청구하거나 확인할 급식 대상이 없습니다."
                        + _lunch_exclusion_notice(prepared.calculation_manifest)
                    )

            refreshed = next_available_document_output(
                selection.document,
                selection.directory,
                selection.mode,
            )
            template_path = self._template_path(template_setting, action)
            custom_delivery_template = None
            report_layout = None
            if action in (DocumentAction.DELIVERY_REPORT, DocumentAction.DELIVERY_SUBSTITUTE):
                from .delivery_template import DeliveryTemplateStore
                from src.excel.delivery_templates import validate_delivery_template
                delivery_profile = template_setting.profile if template_setting is not None else DocumentTemplateProfile.SCHOOL_MEAL
                delivery_store = DeliveryTemplateStore(str(self._session.credentials.database_id), profile=delivery_profile)
                custom_delivery_template = delivery_store.selected(action)
                if action is DocumentAction.DELIVERY_REPORT and not happy_report:
                    report_layout = delivery_store.report_layout(custom_delivery_template)
                if custom_delivery_template is not None and not happy_report:
                    if action is not DocumentAction.DELIVERY_SUBSTITUTE:
                        validate_delivery_template(custom_delivery_template, action.value)
                    template_path = custom_delivery_template
                    if action is DocumentAction.DELIVERY_SUBSTITUTE:
                        from src.excel.substitute_template_columns import sync_substitute_template
                        from src.services.sqlite_delivery_substitute_service import all_substitute_template_columns
                        catalog = {column.key: column for column in all_substitute_template_columns(current_roster)}
                        catalog.update({column.key: column for column in prepared.columns})
                        template_resolution = delivery_store.substitute_backup.resolve(template_path)
                        if not template_resolution.used_previous:
                            sync_substitute_template(template_path, tuple(catalog.values()), options.columns)
                            template_resolution = delivery_store.substitute_backup.resolve(template_path)
            if action is DocumentAction.DELIVERY_SUBSTITUTE and template_resolution is None:
                template_resolution = delivery_store.substitute_backup.resolve(template_path)
            if template_path is not None and not template_path.is_file() and template_resolution is None:
                raise FileNotFoundError(
                    f"문서 양식 파일을 찾을 수 없습니다: {template_path.name}"
                )
            source_template_path = template_path
            template_bytes = None
            happy_templates = {}
            happy_template_manifest = {}
            if happy_report:
                template_temp = TemporaryDirectory(prefix="happy-templates-")
                store = DeliveryTemplateStore(str(self._session.credentials.database_id), profile=delivery_profile)
                variants = []
                if any(report.show_term or report.breakfast_total or report.dinner_total for report in prepared.reports):
                    variants.append(("dinner", "석식"))
                if any(report.show_lunch or report.lunch_total for report in prepared.reports):
                    variants.append(("lunch", "중식"))
                for variant, meal in variants:
                    source = store.selected(action, meal=meal) or Path(self._settings.get_happy_report_template_path(meal))
                    contents = source.read_bytes()
                    frozen = Path(template_temp.name) / (variant + ".xlsx")
                    frozen.write_bytes(contents)
                    validate_delivery_template(frozen, "happy_report_" + variant)
                    happy_templates[variant] = frozen
                    happy_template_manifest[variant] = {"filename": source.name, "sha256": hashlib.sha256(contents).hexdigest(), "byte_size": len(contents)}
                    if template_bytes is None:
                        template_bytes, template_path, source_template_path = contents, frozen, source
            elif action in (DocumentAction.DELIVERY_REPORT, DocumentAction.DELIVERY_SUBSTITUTE):
                template_bytes = template_resolution.contents if template_resolution is not None else template_path.read_bytes()
                template_temp = TemporaryDirectory(prefix="delivery-template-")
                template_path = Path(template_temp.name) / source_template_path.name
                template_path.write_bytes(template_bytes)
                if action is DocumentAction.DELIVERY_SUBSTITUTE or custom_delivery_template is not None:
                    validate_delivery_template(template_path, action.value)
            if action is DocumentAction.INVOICE:
                assert template_setting is not None
                profile_key = template_setting.profile.value
                history_column = invoice_settings_from_snapshot(current_snapshot).history_column(profile_key)
                column_mapping = _invoice_column_mapping(
                    template_path,
                    profile_key,
                    prepared.batch.is_vacation_month,
                    history_column=history_column,
                )
                mapping_setting = mapping_setting_from_snapshot(current_snapshot, profile_key, "invoice")
                column_mapping = effective_mapping(
                    column_mapping,
                    load_mapping_overrides(current_snapshot, profile_key, "invoice"),
                )
                column_fallbacks = effective_fallbacks(column_mapping, load_mapping_fallbacks(current_snapshot, profile_key, "invoice"), document_kind="invoice")
                _validate_custom_mapping_sources(column_mapping, current_roster)
                _validate_custom_mapping_sources(column_fallbacks, current_roster)
                _count, publication = self._invoice_writer(
                    prepared.batch,
                    column_mapping,
                    str(refreshed.output_path),
                    str(template_path),
                    meal_type=profile_key,
                    global_note=prepared.global_note,
                    history_note_column=history_column,
                    output_password=password_setting.password,
                    overwrite=False,
                    **({"column_fallbacks": column_fallbacks} if column_fallbacks else {}),
                )
                kind = DocumentKind.INVOICE
                writer_name = "invoice_generator.make_invoice_publication"
            elif action is DocumentAction.CONFIRMATION:
                assert template_setting is not None
                profile_key = template_setting.profile.value
                column_mapping = _confirmation_column_mapping()
                mapping_setting = mapping_setting_from_snapshot(current_snapshot, profile_key, "confirmation")
                column_mapping = effective_mapping(
                    column_mapping,
                    load_mapping_overrides(current_snapshot, profile_key, "confirmation"),
                )
                column_fallbacks = effective_fallbacks(column_mapping, load_mapping_fallbacks(current_snapshot, profile_key, "confirmation"), document_kind="confirmation")
                from src.services.document_column_mappings import confirmation_template_fields
                from src.templates.confirmation_fields import placeholder_mapping
                placeholder_defaults, _ = confirmation_template_fields(
                    template_path, self._settings.get("templates", "confirm_sheet_names"), current_roster)
                column_mapping.update(placeholder_mapping(placeholder_defaults, column_mapping))
                column_fallbacks.update(placeholder_mapping(
                    {target: "" for target in placeholder_defaults}, column_fallbacks))
                _validate_custom_mapping_sources(column_mapping, current_roster)
                _validate_custom_mapping_sources(column_fallbacks, current_roster)
                _created, publication = self._confirmation_writer(
                    prepared.batch,
                    column_mapping,
                    refreshed.output_path,
                    str(template_path),
                    meal_type=profile_key,
                    output_password=password_setting.password,
                    overwrite=False,
                    single_meal_first=template_setting.confirmation_single_meal_first,
                    include_next_month_weekend=template_setting.confirmation_include_next_month_weekend,
                    **({"column_fallbacks": column_fallbacks} if column_fallbacks else {}),
                )
                kind = DocumentKind.CONFIRMATION
                writer_name = "confirm_generator.make_confirm_publication"
            elif action is DocumentAction.DELIVERY_SUBSTITUTE:
                applied = prepared.calculation_manifest["column_mapping"]
                column_mapping = applied["mapping"]
                column_fallbacks = applied["fallbacks"]
                mapping_setting = (mapping_setting_from_snapshot(current_snapshot, applied["profile"], "substitute")
                                   if selection.document.substitute_options.fallbacks is None else None)
                publication = self._substitute_writer(
                    prepared, selection.document.substitute_options, refreshed.output_path,
                    output_password=password_setting.password, overwrite=False,
                    template_path=template_path,
                )
                kind = DocumentKind.DELIVERY_SUBSTITUTE
                writer_name = "substitute_generator.make_substitute_publication"
            elif happy_report:
                applied = prepared.calculation_manifest["column_mapping"]
                column_mapping, column_fallbacks = applied["mapping"], applied["fallbacks"]
                mapping_setting = mapping_setting_from_snapshot(current_snapshot, "행복도시락", "daily_report")
                publication = self._happy_report_writer(prepared.reports, refreshed.output_path,
                    happy_templates, output_password=None, overwrite=False)
                kind = DocumentKind.DELIVERY_REPORT
                writer_name = "happy_delivery_report.make_happy_report_publication"
            else:
                column_mapping = {}
                column_fallbacks = {}
                mapping_setting = None
                publication = self._report_writer(
                    prepared.reports,
                    refreshed.output_path,
                    template_path,
                    output_password=None,
                    overwrite=False,
                    report_layout=report_layout,
                    **({"preserve_template_styles": True} if custom_delivery_template is not None else {}),
                )
                kind = DocumentKind.DELIVERY_REPORT
                writer_name = "report_generator.make_report_publication"

            generated_at = self._generated_at_provider()
            if generated_at.tzinfo is None or generated_at.utcoffset() is None:
                raise ValueError("문서 생성 시각에는 시간대가 있어야 합니다.")
            template_manifest: dict[str, object] = {
                "render_contract_version": DOCUMENT_RENDER_CONTRACT_VERSION,
                "template_filename": source_template_path.name if source_template_path else None,
                "template_sha256": hashlib.sha256(template_bytes).hexdigest() if template_bytes is not None else _file_sha256(template_path) if template_path else None,
                "template_byte_size": len(template_bytes) if template_bytes is not None else template_path.stat().st_size if template_path else None,
                "writer": writer_name,
                "column_mapping": dict(sorted(column_mapping.items())),
                "column_fallbacks": dict(sorted(column_fallbacks.items())),
                **({"history_note_column": history_column} if action is DocumentAction.INVOICE else {}),
                **({"single_meal_first": template_setting.confirmation_single_meal_first,
                    "include_next_month_weekend": template_setting.confirmation_include_next_month_weekend}
                   if action is DocumentAction.CONFIRMATION else {}),
                "content_sha256": publication.content_sha256,
                "export_password": (
                    password_setting.public_manifest()
                    if password_setting is not None else {"protected": False}
                ),
            }
            if happy_report:
                template_manifest["happy_report_render_contract_version"] = HAPPY_REPORT_RENDER_VERSION
                template_manifest["templates"] = happy_template_manifest
            if action is DocumentAction.DELIVERY_REPORT:
                template_manifest["daily_report_layout"] = "fixed_template"
                template_manifest["daily_report_layout_version"] = 2 if happy_report else 4
                if not happy_report:
                    template_manifest["daily_report_rows"] = report_layout.manifest()
                    template_manifest["daily_report_change_fill"] = "C5D9F1"
            if action is DocumentAction.DELIVERY_SUBSTITUTE:
                template_manifest["substitute_render_contract_version"] = SUBSTITUTE_RENDER_CONTRACT_VERSION
                template_manifest["substitute_options"] = selection.document.substitute_options.manifest()
                template_manifest["columns"] = [
                    {"key": column.key, "label": column.label} for column in prepared.columns
                    if column.key in selection.document.substitute_options.columns
                ]
                template_manifest["layout"] = "template_openpyxl_a4_group_safe"
                template_manifest["template_used_previous_valid"] = template_resolution.used_previous
                if template_resolution.used_previous:
                    template_manifest["template_fallback_reason"] = template_resolution.reason
            if action in (DocumentAction.DELIVERY_REPORT, DocumentAction.DELIVERY_SUBSTITUTE):
                template_manifest["delivery_template_profile"] = delivery_profile.value
            if template_setting is not None:
                template_manifest[
                    "template_setting"
                ] = template_setting.public_manifest()
            if template_setting is not None or action is DocumentAction.DELIVERY_SUBSTITUTE:
                template_manifest["column_mapping_setting"] = (
                    mapping_setting.public_manifest() if mapping_setting is not None else None
                )
            run = DocumentRun(
                run_id=self._run_id_factory(),
                kind=kind,
                source_revision_id=period.source.revision_id,
                source_revision_display_code=period.source.display_code,
                period_start=period.starts_on,
                period_end=period.ends_on,
                generated_at=generated_at,
                actor=self._actor_provider(),
                calculation_manifest=prepared.calculation_manifest,
                template_manifest=template_manifest,
                output_filename=refreshed.filename,
                output_sha256=publication.output_sha256,
                output_byte_size=publication.output_byte_size,
            )
            result = GeneratedDocumentResult(
                refreshed,
                generated_at,
                publication.output_sha256,
                publication.output_byte_size,
                lunch_exclusions=lunch_schedule_exclusion_lines(prepared.calculation_manifest),
            )
            # Verify the published file before sealing a successful document run.
            backup_result = self._session.append_document_run(run)
        except Exception as error:
            orphan_warning = ""
            if publication is not None and refreshed is not None:
                try:
                    path = refreshed.output_path
                    if path.exists():
                        # A user or another process may have replaced the file
                        # after publication. Only remove our unchanged bytes.
                        if (path.stat().st_size != publication.output_byte_size
                                or _file_sha256(path) != publication.output_sha256):
                            orphan_warning = (
                                "\n\n같은 이름의 파일 내용이 달라 파일을 그대로 두었습니다. "
                                f"저장 폴더에서 {refreshed.filename} 파일을 확인해주세요."
                            )
                        else:
                            path.unlink()
                except OSError:
                    orphan_warning = (
                        "\n\n생성 이력을 저장하지 못했지만 파일 삭제도 실패했습니다. "
                        f"저장 폴더에서 {refreshed.filename} 파일을 확인해주세요."
                    )
            detail = (
                "같은 이름의 파일이 새로 생겨 덮어쓰지 않았습니다. 다시 만들면 다른 파일명을 사용합니다."
                if isinstance(error, FileExistsError) else user_error(error)
            )
            raise _DocumentGenerationError(
                detail + orphan_warning, current_roster,
                person_id=error.person_id if isinstance(error, HouseholdServiceDatesError) else None,
            ) from error
        finally:
            if template_temp is not None:
                template_temp.cleanup()

        return DocumentGenerationOutcome(
            DocumentGenerationStatus.COMPLETED,
            result,
            current_roster,
            backup_result,
            template_resolution.warning if template_resolution is not None else None,
        )

    def _template_path(
        self,
        setting,
        action: DocumentAction,
    ) -> Path:
        if action is DocumentAction.DELIVERY_SUBSTITUTE:
            return Path(self._settings.get_substitute_template_path(setting.profile.value if setting else "급식")).resolve()
        if action is DocumentAction.DELIVERY_REPORT:
            if setting is not None and setting.profile is DocumentTemplateProfile.HAPPY_LUNCHBOX:
                return Path(self._settings.get_happy_report_template_path()).resolve()
            return Path(self._settings.get_report_template_path()).resolve()
        if setting is None:
            raise ValueError("청구서·확인서 문서 양식 설정이 없습니다.")
        profile: DocumentTemplateProfile = setting.profile
        if action is DocumentAction.INVOICE:
            value = self._settings.get_invoice_template_path(profile.value)
        else:
            value = self._settings.get_confirm_template_path(profile.value)
        return Path(value).resolve()


def _invoice_column_mapping(
    template_path: Path,
    profile_key: str,
    is_vacation_month: bool,
    *, history_column: str | None = None,
) -> dict[str, str]:
    return invoice_default_mapping(template_path, profile_key, is_vacation_month, history_column=history_column)


def _confirmation_column_mapping() -> dict[str, str]:
    return confirmation_default_mapping()


def _validate_custom_mapping_sources(column_mapping: Mapping[str, str], roster: RosterSnapshot) -> None:
    known = {f"custom:{definition.definition_id}" for definition in roster.custom_fields}
    for target, source in column_mapping.items():
        if source.startswith("custom:") and source not in known:
            raise ValueError(f"{target} 칼럼에 연결된 사용자 정의 항목이 현재 명단에 없습니다. 설정에서 다시 연결해주세요.")


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _utc_now() -> datetime:
    return datetime.now(UTC)
