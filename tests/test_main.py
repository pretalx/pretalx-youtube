import base64
import json
from unittest.mock import MagicMock, patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django_scopes import scope
from rest_framework.test import APIClient

from pretalx.agenda.signals import register_recording_provider
from pretalx.event.models import Event

from pretalx_youtube.api import (
    YouTubeLinkSerializer,
    YouTubeLinkViewSet,
    YouTubeLinkWriteSerializer,
)
from pretalx_youtube.forms import YouTubeUrlForm
from pretalx_youtube.models import YouTubeLink, YouTubeWebhookSettings
from pretalx_youtube.recording import YouTubeProvider
from pretalx_youtube.signals import youtube_settings
from pretalx_youtube.utils import extract_video_id
from pretalx_youtube.views import YouTubeSettings, _find_submission

SETTINGS_URL_NAME = "plugins:pretalx_youtube:settings"


def _plugin_log_count(submission):
    return (
        submission.logged_actions()
        .filter(action_type__startswith="pretalx_youtube.")
        .count()
    )


WEBHOOK_URL_NAME = "plugins:pretalx_youtube:c3voc_webhook"


@pytest.mark.django_db
def test_orga_can_access_settings(orga_client, event):
    response = orga_client.get(
        reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug}), follow=True
    )
    assert response.status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("user_fixture", "expected"),
    ((None, 302), ("outsider_user", 404), ("review_user", 404)),
)
def test_settings_rejects_unauthorised_users(
    client, event, slot, request, user_fixture, expected
):
    if user_fixture:
        client.force_login(request.getfixturevalue(user_fixture))
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    code = slot.submission.code
    get_response = client.get(url)
    post_response = client.post(
        url, {f"video_id_{code}": "https://www.youtube.com/watch?v=test123"}
    )
    assert get_response.status_code == expected
    assert post_response.status_code == expected
    if expected == 302:
        assert "/login/" in get_response.url
    with scope(event=event):
        assert not YouTubeLink.objects.filter(submission__code=code).exists()


# -- Model tests --


@pytest.mark.django_db
def test_youtube_link_properties(youtube_link):
    assert (
        youtube_link.player_link == "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ"
    )
    assert youtube_link.youtube_link == "https://youtube.com/watch?v=dQw4w9WgXcQ"
    assert "iframe" in youtube_link.iframe
    assert youtube_link.player_link in youtube_link.iframe


@pytest.mark.django_db
def test_youtube_link_iframe_escapes_video_id(confirmed_submission):
    # The iframe is rendered with |safe on the public talk page; even though the
    # video_id is short and charset-validated on write, the markup itself must
    # escape it as defence in depth.
    with scope(event=confirmed_submission.event):
        link = YouTubeLink.objects.create(
            submission=confirmed_submission, video_id='"><b>x'
        )
    iframe = link.iframe
    assert "<b>" not in iframe
    assert "&quot;&gt;&lt;b&gt;" in iframe


@pytest.mark.parametrize(
    "url",
    (
        'https://www.youtube.com/watch?v="><b>',
        "https://www.youtube.com/watch?v=ab cd",
        "https://www.youtube.com/embed/<script>",
    ),
)
def test_extract_video_id_rejects_non_charset(url):
    assert extract_video_id(url) is None


# -- Recording provider tests --


@pytest.mark.django_db
def test_recording_provider_with_link(event, confirmed_submission, youtube_link):
    provider = YouTubeProvider(event)
    with scope(event=event):
        result = provider.get_recording(confirmed_submission)
    assert result is not None
    assert "iframe" in result
    assert result["csp_header"] == "https://www.youtube-nocookie.com/"


@pytest.mark.django_db
def test_recording_provider_without_link(event, confirmed_submission):
    provider = YouTubeProvider(event)
    with scope(event=event):
        result = provider.get_recording(confirmed_submission)
    assert result is None


# -- Form tests --


@pytest.mark.django_db
def test_url_form_no_schedule(event):
    with scope(event=event):
        form = YouTubeUrlForm(event=event)
    assert len(form.fields) == 0


@pytest.mark.django_db
def test_url_form_with_schedule(event, slot):
    with scope(event=event):
        form = YouTubeUrlForm(event=event)
    assert len(form.fields) == 1


@pytest.mark.django_db
def test_url_form_with_existing_link(event, slot, youtube_link):
    with scope(event=event):
        form = YouTubeUrlForm(event=event)
    field = next(iter(form.fields.values()))
    assert field.initial == youtube_link.youtube_link


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("url", "expected_id"),
    (
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        (
            "https://youtu.be/dQw4w9WgXcQ?list=PLmfWO7gH1WEvXcXh0KOA3tDmG13Kn10fO",
            "dQw4w9WgXcQ",
        ),
        (
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLmfWO7gH1WEvXcXh0KOA",
            "dQw4w9WgXcQ",
        ),
        ("https://www.youtube.com/embed/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ),
)
def test_url_form_clean_valid(event, slot, url, expected_id):
    code = slot.submission.code
    with scope(event=event):
        form = YouTubeUrlForm(data={f"video_id_{code}": url}, event=event)
        assert form.is_valid(), form.errors
        assert form.cleaned_data[f"video_id_{code}"] == expected_id


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url",
    ("https://example.com/video", "https://www.youtube.com/", "https://youtu.be/"),
)
def test_url_form_clean_invalid_url(event, slot, url):
    code = slot.submission.code
    with scope(event=event):
        form = YouTubeUrlForm(data={f"video_id_{code}": url}, event=event)
        assert not form.is_valid()


@pytest.mark.django_db
def test_url_form_clean_empty(event, slot):
    code = slot.submission.code
    with scope(event=event):
        form = YouTubeUrlForm(data={f"video_id_{code}": ""}, event=event)
        assert form.is_valid()
        assert form.cleaned_data[f"video_id_{code}"] is None


@pytest.mark.django_db
def test_url_form_save_creates_link(event, slot):
    code = slot.submission.code
    with scope(event=event):
        form = YouTubeUrlForm(
            data={f"video_id_{code}": "https://www.youtube.com/watch?v=abc123"},
            event=event,
        )
        assert form.is_valid()
        form.save()
        assert YouTubeLink.objects.filter(submission=slot.submission).exists()
        assert YouTubeLink.objects.get(submission=slot.submission).video_id == "abc123"


@pytest.mark.django_db
def test_url_form_save_deletes_link(event, slot, youtube_link):
    code = slot.submission.code
    with scope(event=event):
        form = YouTubeUrlForm(data={f"video_id_{code}": ""}, event=event)
        assert form.is_valid()
        form.save()
        assert not YouTubeLink.objects.filter(submission=slot.submission).exists()
        log = slot.submission.logged_actions().get(
            action_type="pretalx_youtube.link.deleted"
        )
        assert log.display

        form = YouTubeUrlForm(data={f"video_id_{code}": ""}, event=event)
        assert form.is_valid()
        form.save()
        assert _plugin_log_count(slot.submission) == 1


# -- View tests --


@pytest.mark.django_db
def test_settings_shows_no_schedule_message(orga_client, event):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    response = orga_client.get(url, follow=True)
    assert response.status_code == 200


@pytest.mark.django_db
def test_post_no_schedule_shows_error(orga_client, event):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    response = orga_client.post(url, data={}, follow=True)
    assert response.status_code == 200


@pytest.mark.django_db
def test_post_manual_url(orga_client, orga_user, event, slot):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    code = slot.submission.code
    response = orga_client.post(
        url,
        data={f"video_id_{code}": "https://www.youtube.com/watch?v=test123"},
        follow=True,
    )
    assert response.status_code == 200
    orga_client.post(
        url, data={f"video_id_{code}": "https://www.youtube.com/watch?v=test123"}
    )
    with scope(event=event):
        assert YouTubeLink.objects.filter(submission__code=code).exists()
        log = slot.submission.logged_actions().get(
            action_type="pretalx_youtube.link.changed"
        )
        assert log.person == orga_user
        assert log.display


@pytest.mark.django_db
def test_post_invalid_manual_url(orga_client, event, slot):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    code = slot.submission.code
    response = orga_client.post(
        url, data={f"video_id_{code}": "https://example.com/notaurl"}, follow=True
    )
    assert response.status_code == 200
    with scope(event=event):
        assert not YouTubeLink.objects.filter(submission__code=code).exists()


@pytest.mark.django_db
def test_upload_json_file(orga_client, event, slot):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    code = slot.submission.code
    data = json.dumps([{"submission": code, "video_id": "jsonvid1"}])
    upload = SimpleUploadedFile(
        "data.json", data.encode(), content_type="application/json"
    )
    response = orga_client.post(
        url, data={"action": "upload", "file": upload}, follow=True
    )
    assert response.status_code == 200
    with scope(event=event):
        assert YouTubeLink.objects.filter(
            submission__code=code, video_id="jsonvid1"
        ).exists()


@pytest.mark.django_db
def test_upload_csv_file(orga_client, event, slot):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    code = slot.submission.code
    csv_content = f"submission,video_id\n{code},csvvid1\n"
    upload = SimpleUploadedFile(
        "data.csv", csv_content.encode(), content_type="text/csv"
    )
    response = orga_client.post(
        url, data={"action": "upload", "file": upload}, follow=True
    )
    assert response.status_code == 200
    with scope(event=event):
        assert YouTubeLink.objects.filter(
            submission__code=code, video_id="csvvid1"
        ).exists()


@pytest.mark.django_db
def test_upload_invalid_file_type(orga_client, event, slot):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    upload = SimpleUploadedFile("data.txt", b"hello", content_type="text/plain")
    response = orga_client.post(
        url, data={"action": "upload", "file": upload}, follow=True
    )
    assert response.status_code == 200


@pytest.mark.django_db
def test_upload_no_file(orga_client, event, slot):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    response = orga_client.post(url, data={"action": "upload"}, follow=True)
    assert response.status_code == 200


@pytest.mark.django_db
def test_upload_invalid_json_content(orga_client, event, slot):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    data = json.dumps([{"submission": "NONEXIST", "video_id": "vid1"}])
    upload = SimpleUploadedFile(
        "data.json", data.encode(), content_type="application/json"
    )
    response = orga_client.post(
        url, data={"action": "upload", "file": upload}, follow=True
    )
    assert response.status_code == 200


# -- API tests --


@pytest.mark.django_db
def test_api_list(api_client, event, youtube_link):
    response = api_client.get(f"/api/events/{event.slug}/p/youtube/")
    assert response.status_code == 200
    data = response.json()
    assert data["count"] == 1
    assert data["results"][0]["video_id"] == "dQw4w9WgXcQ"
    assert (
        data["results"][0]["youtube_link"] == "https://youtube.com/watch?v=dQw4w9WgXcQ"
    )


@pytest.mark.django_db
def test_api_detail(api_client, event, youtube_link):
    code = youtube_link.submission.code
    response = api_client.get(f"/api/events/{event.slug}/p/youtube/{code}/")
    assert response.status_code == 200
    data = response.json()
    assert data["video_id"] == "dQw4w9WgXcQ"


@pytest.mark.django_db
def test_api_create(api_client, event, confirmed_submission):
    response = api_client.post(
        f"/api/events/{event.slug}/p/youtube/",
        data={"submission": confirmed_submission.code, "video_id": "newvid123"},
        format="json",
    )
    assert response.status_code == 201
    with scope(event=event):
        assert YouTubeLink.objects.filter(
            submission=confirmed_submission, video_id="newvid123"
        ).exists()


@pytest.mark.django_db
def test_api_update(api_client, event, youtube_link):
    code = youtube_link.submission.code
    response = api_client.patch(
        f"/api/events/{event.slug}/p/youtube/{code}/",
        data={"video_id": "updated123"},
        format="json",
    )
    assert response.status_code == 200
    api_client.patch(
        f"/api/events/{event.slug}/p/youtube/{code}/",
        data={"video_id": "updated123"},
        format="json",
    )
    with scope(event=event):
        youtube_link.refresh_from_db()
        assert _plugin_log_count(youtube_link.submission) == 1
    assert youtube_link.video_id == "updated123"


@pytest.mark.django_db
def test_api_create_duplicate_updates(api_client, event, youtube_link):
    code = youtube_link.submission.code
    response = api_client.post(
        f"/api/events/{event.slug}/p/youtube/",
        data={"submission": code, "video_id": "replaced"},
        format="json",
    )
    assert response.status_code == 201
    with scope(event=event):
        assert YouTubeLink.objects.filter(submission__code=code).count() == 1
        assert YouTubeLink.objects.get(submission__code=code).video_id == "replaced"


@pytest.mark.django_db
def test_api_create_strips_url_from_video_id(api_client, event, confirmed_submission):
    response = api_client.post(
        f"/api/events/{event.slug}/p/youtube/",
        data={"submission": confirmed_submission.code, "video_id": "be/abc123"},
        format="json",
    )
    assert response.status_code == 201
    with scope(event=event):
        assert (
            YouTubeLink.objects.get(submission=confirmed_submission).video_id
            == "abc123"
        )


@pytest.mark.django_db
def test_api_create_rejects_invalid_video_id(api_client, event, confirmed_submission):
    response = api_client.post(
        f"/api/events/{event.slug}/p/youtube/",
        data={"submission": confirmed_submission.code, "video_id": "not a valid id!"},
        format="json",
    )
    assert response.status_code == 400
    assert response.data["video_id"] == ["This is not a valid YouTube video id."]
    with scope(event=event):
        assert not YouTubeLink.objects.filter(submission=confirmed_submission).exists()


@pytest.mark.django_db
def test_api_bulk_import_json(api_client, event, confirmed_submission):
    data = [{"submission": confirmed_submission.code, "video_id": "bulkvid1"}]
    response = api_client.post(
        f"/api/events/{event.slug}/p/youtube/import/", data=data, format="json"
    )
    assert response.status_code == 201
    with scope(event=event):
        assert YouTubeLink.objects.filter(
            submission=confirmed_submission, video_id="bulkvid1"
        ).exists()


@pytest.mark.django_db
def test_api_bulk_import_parser_returns_none(api_client, event):
    with patch("pretalx_youtube.api.parsers.FileUploadParser") as mock_cls:
        mock_instance = MagicMock()
        mock_instance.parse.return_value = None
        mock_cls.return_value = mock_instance
        response = api_client.post(
            f"/api/events/{event.slug}/p/youtube/import/",
            data=b"x",
            content_type="text/csv",
        )
    assert response.status_code == 400


@pytest.mark.django_db
def test_api_bulk_import_too_many_files(api_client, event):
    with patch("pretalx_youtube.api.parsers.FileUploadParser") as mock_cls:
        mock_instance = MagicMock()
        mock_instance.parse.return_value = {"a": "1", "b": "2"}
        mock_cls.return_value = mock_instance
        response = api_client.post(
            f"/api/events/{event.slug}/p/youtube/import/",
            data=b"x",
            content_type="text/csv",
        )
    assert response.status_code == 400


@pytest.mark.django_db
def test_api_bulk_import_csv_file(api_client, event, confirmed_submission):
    csv_content = f"submission,video_id\n{confirmed_submission.code},csvvid1\n"
    with patch("pretalx_youtube.api.parsers.FileUploadParser") as mock_cls:
        mock_instance = MagicMock()
        mock_instance.parse.return_value = {"file": csv_content}
        mock_cls.return_value = mock_instance
        response = api_client.post(
            f"/api/events/{event.slug}/p/youtube/import/",
            data=b"x",
            content_type="text/csv",
        )
    assert response.status_code == 201
    with scope(event=event):
        assert YouTubeLink.objects.filter(
            submission=confirmed_submission, video_id="csvvid1"
        ).exists()


@pytest.mark.django_db
def test_api_serializer_without_context():
    serializer = YouTubeLinkSerializer()
    assert not hasattr(serializer, "event")


@pytest.mark.django_db
def test_api_write_serializer_without_context():
    serializer = YouTubeLinkWriteSerializer()
    assert not hasattr(serializer, "event")


@pytest.mark.django_db
def test_api_viewset_queryset_no_event():
    viewset = YouTubeLinkViewSet()
    viewset.request = MagicMock(event=None)
    assert list(viewset.get_queryset()) == []


@pytest.mark.django_db
def test_api_viewset_permission_object(event):
    viewset = YouTubeLinkViewSet()
    viewset.request = MagicMock(event=event)
    assert viewset.get_permission_object() == event


# -- Signal tests --


@pytest.mark.django_db
def test_nav_event_settings_signal(orga_client, event):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    response = orga_client.get(url, follow=True)
    assert response.status_code == 200


@pytest.mark.django_db
def test_register_recording_provider_signal(event):
    responses = register_recording_provider.send(sender=event)
    providers = [r for _, r in responses]
    assert any(isinstance(p, YouTubeProvider) for p in providers)


# -- Misc view/form coverage --


def test_get_success_url_returns_request_path():
    view = YouTubeSettings()
    view.request = MagicMock(path="/some/settings/path")
    assert view.get_success_url() == "/some/settings/path"


@pytest.mark.django_db
def test_url_form_rejects_overly_long_id(event, slot):
    code = slot.submission.code
    long_url = "https://www.youtube.com/embed/" + "a" * 25
    with scope(event=event):
        form = YouTubeUrlForm(data={f"video_id_{code}": long_url}, event=event)
        assert not form.is_valid()


# -- c3voc webhook tests --


VALID_VIDEO_URL = "https://www.youtube.com/watch?v=abcDEF12345"
VALID_VIDEO_ID = "abcDEF12345"


@pytest.fixture
def webhook_settings(event):
    return YouTubeWebhookSettings.objects.create(event=event, token="secret-token-xyz")


def _payload(event, submission, *, enabled=True, urls=None, conference=None):
    return {
        "announcement": None,
        "is_master": True,
        "fahrplan": {
            "conference": conference or event.slug,
            "guid": None,
            "id": submission.pk,
            "language": "eng",
            "slug": f"{event.slug}-{submission.pk}-test-talk",
            "title": submission.title,
        },
        "voctoweb": {"enabled": False},
        "youtube": {
            "enabled": enabled,
            "privacy": "public",
            "publish_at": None,
            "urls": urls if urls is not None else [VALID_VIDEO_URL],
        },
        "rclone": {"enabled": False},
    }


def _post_webhook(client, event, payload, *, token=None, header=None):
    url = reverse(WEBHOOK_URL_NAME, kwargs={"event": event.slug})
    extra = {}
    if header is not None:
        extra["HTTP_AUTHORIZATION"] = header
    elif token is not None:
        extra["HTTP_AUTHORIZATION"] = token
    return client.post(
        url, data=json.dumps(payload), content_type="application/json", **extra
    )


@pytest.mark.django_db
def test_webhook_requires_auth(client, event, webhook_settings, confirmed_submission):
    response = _post_webhook(client, event, _payload(event, confirmed_submission))
    assert response.status_code == 403


@pytest.mark.django_db
def test_webhook_rejects_wrong_token(
    client, event, webhook_settings, confirmed_submission
):
    response = _post_webhook(
        client, event, _payload(event, confirmed_submission), token="nope"
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_webhook_rejects_bearer_scheme(
    client, event, webhook_settings, confirmed_submission
):
    response = _post_webhook(
        client,
        event,
        _payload(event, confirmed_submission),
        header=f"Bearer {webhook_settings.token}",
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_webhook_accepts_plain_token(
    client, event, webhook_settings, confirmed_submission
):
    response = _post_webhook(
        client,
        event,
        _payload(event, confirmed_submission),
        token=webhook_settings.token,
    )
    assert response.status_code == 204
    with scope(event=event):
        link = YouTubeLink.objects.get(submission=confirmed_submission)
    assert link.video_id == VALID_VIDEO_ID


@pytest.mark.django_db
def test_webhook_accepts_basic_auth(
    client, event, webhook_settings, confirmed_submission
):
    credentials = base64.b64encode(
        f"voctopublish:{webhook_settings.token}".encode()
    ).decode()
    response = _post_webhook(
        client,
        event,
        _payload(event, confirmed_submission),
        header=f"Basic {credentials}",
    )
    assert response.status_code == 204
    with scope(event=event):
        assert YouTubeLink.objects.filter(submission=confirmed_submission).exists()


@pytest.mark.django_db
def test_webhook_rejects_basic_auth_with_wrong_password(
    client, event, webhook_settings, confirmed_submission
):
    credentials = base64.b64encode(b"voctopublish:wrong").decode()
    response = _post_webhook(
        client,
        event,
        _payload(event, confirmed_submission),
        header=f"Basic {credentials}",
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_webhook_rejects_basic_auth_without_colon(
    client, event, webhook_settings, confirmed_submission
):
    credentials = base64.b64encode(b"nocolon").decode()
    response = _post_webhook(
        client,
        event,
        _payload(event, confirmed_submission),
        header=f"Basic {credentials}",
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_webhook_rejects_malformed_basic_auth(
    client, event, webhook_settings, confirmed_submission
):
    response = _post_webhook(
        client,
        event,
        _payload(event, confirmed_submission),
        header="Basic !!!not-base64!!!",
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_webhook_rejects_empty_basic_password(
    client, event, webhook_settings, confirmed_submission
):
    credentials = base64.b64encode(b"user:").decode()
    response = _post_webhook(
        client,
        event,
        _payload(event, confirmed_submission),
        header=f"Basic {credentials}",
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_webhook_unknown_event_is_rejected(client, webhook_settings, event):
    url = reverse(WEBHOOK_URL_NAME, kwargs={"event": event.slug}).replace(
        event.slug, "doesnotexist"
    )
    response = client.post(
        url,
        data=json.dumps({}),
        content_type="application/json",
        HTTP_AUTHORIZATION=webhook_settings.token,
    )
    assert response.status_code in (403, 404)


@pytest.mark.django_db
def test_webhook_plugin_disabled_is_rejected(
    client, event, webhook_settings, confirmed_submission
):
    event.plugins = ""
    event.save()
    response = _post_webhook(
        client,
        event,
        _payload(event, confirmed_submission),
        token=webhook_settings.token,
    )
    assert response.status_code in (403, 404)


@pytest.mark.django_db
def test_webhook_without_settings_returns_403(client, event, confirmed_submission):
    response = _post_webhook(
        client, event, _payload(event, confirmed_submission), token="anything"
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_webhook_rejects_non_json(client, event, webhook_settings):
    url = reverse(WEBHOOK_URL_NAME, kwargs={"event": event.slug})
    response = client.post(
        url,
        data="not json",
        content_type="application/json",
        HTTP_AUTHORIZATION=webhook_settings.token,
    )
    assert response.status_code == 400


@pytest.mark.django_db
def test_webhook_rejects_non_object_payload(client, event, webhook_settings):
    url = reverse(WEBHOOK_URL_NAME, kwargs={"event": event.slug})
    response = client.post(
        url,
        data=json.dumps([1, 2, 3]),
        content_type="application/json",
        HTTP_AUTHORIZATION=webhook_settings.token,
    )
    assert response.status_code == 400


@pytest.mark.django_db
def test_webhook_disabled_youtube_is_noop(
    client, event, webhook_settings, confirmed_submission
):
    response = _post_webhook(
        client,
        event,
        _payload(event, confirmed_submission, enabled=False),
        token=webhook_settings.token,
    )
    assert response.status_code == 204
    with scope(event=event):
        assert not YouTubeLink.objects.filter(submission=confirmed_submission).exists()


@pytest.mark.django_db
def test_webhook_empty_urls_returns_400(
    client, event, webhook_settings, confirmed_submission
):
    response = _post_webhook(
        client,
        event,
        _payload(event, confirmed_submission, urls=[]),
        token=webhook_settings.token,
    )
    assert response.status_code == 400


@pytest.mark.django_db
def test_webhook_urls_wrong_type_returns_400(
    client, event, webhook_settings, confirmed_submission
):
    payload = _payload(event, confirmed_submission)
    payload["youtube"]["urls"] = "https://youtu.be/abc"
    response = _post_webhook(client, event, payload, token=webhook_settings.token)
    assert response.status_code == 400


@pytest.mark.django_db
def test_webhook_no_valid_url_returns_400(
    client, event, webhook_settings, confirmed_submission
):
    response = _post_webhook(
        client,
        event,
        _payload(event, confirmed_submission, urls=["https://example.com/foo"]),
        token=webhook_settings.token,
    )
    assert response.status_code == 400


@pytest.mark.django_db
def test_webhook_skips_non_string_url_entries(
    client, event, webhook_settings, confirmed_submission
):
    response = _post_webhook(
        client,
        event,
        _payload(event, confirmed_submission, urls=[123, VALID_VIDEO_URL]),
        token=webhook_settings.token,
    )
    assert response.status_code == 204


@pytest.mark.django_db
def test_webhook_wrong_conference_returns_404(
    client, event, webhook_settings, confirmed_submission
):
    response = _post_webhook(
        client,
        event,
        _payload(event, confirmed_submission, conference="otherconference"),
        token=webhook_settings.token,
    )
    assert response.status_code == 404


@pytest.mark.django_db
def test_webhook_unknown_submission_returns_404(
    client, event, webhook_settings, confirmed_submission
):
    payload = _payload(event, confirmed_submission)
    payload["fahrplan"]["id"] = 9999999
    payload["fahrplan"]["slug"] = f"{event.slug}-9999999-nope"
    response = _post_webhook(client, event, payload, token=webhook_settings.token)
    assert response.status_code == 404


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("event_slug", "export_slug"),
    (
        ("test", "test"),
        ("jh-20.25", "jh-20.25"),
        pytest.param(
            "jh-20.25",
            "jh2025",
            marks=pytest.mark.skipif(
                not hasattr(Event, "frab_slug"), reason="needs Event.frab_slug"
            ),
        ),
    ),
)
def test_webhook_matches_event_slug_and_frab_slug(
    client, event, webhook_settings, confirmed_submission, event_slug, export_slug
):
    event.slug = event_slug
    event.save()
    payload = _payload(event, confirmed_submission, conference=export_slug)
    payload["fahrplan"]["slug"] = f"{export_slug}-{confirmed_submission.pk}-test-talk"
    payload["fahrplan"]["id"] = None
    response = _post_webhook(client, event, payload, token=webhook_settings.token)
    assert response.status_code == 204
    with scope(event=event):
        assert YouTubeLink.objects.filter(submission=confirmed_submission).exists()


@pytest.mark.django_db
def test_webhook_updates_existing_link(
    client, event, webhook_settings, confirmed_submission, youtube_link
):
    response = _post_webhook(
        client,
        event,
        _payload(event, confirmed_submission),
        token=webhook_settings.token,
    )
    assert response.status_code == 204
    _post_webhook(
        client,
        event,
        _payload(event, confirmed_submission),
        token=webhook_settings.token,
    )
    with scope(event=event):
        youtube_link.refresh_from_db()
        log = confirmed_submission.logged_actions().get(
            action_type__startswith="pretalx_youtube."
        )
    assert youtube_link.video_id == VALID_VIDEO_ID
    assert log.action_type == "pretalx_youtube.link.changed"
    assert log.person is None


@pytest.mark.django_db
def test_webhook_only_get_rejected(client, event, webhook_settings):
    url = reverse(WEBHOOK_URL_NAME, kwargs={"event": event.slug})
    response = client.get(url, HTTP_AUTHORIZATION=webhook_settings.token)
    assert response.status_code == 405


@pytest.mark.django_db
def test_settings_page_shows_webhook_config(orga_client, event):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    response = orga_client.get(url)
    assert response.status_code == 200
    # Webhook settings should be auto-created
    with scope(event=event):
        settings = YouTubeWebhookSettings.objects.get(event=event)
    assert settings.token
    assert settings.token.encode() in response.content


@pytest.mark.django_db
def test_settings_rotate_token(orga_client, event):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    orga_client.get(url)  # auto-create
    with scope(event=event):
        original = YouTubeWebhookSettings.objects.get(event=event).token
    response = orga_client.post(url, data={"action": "rotate_token"}, follow=True)
    assert response.status_code == 200
    with scope(event=event):
        new_token = YouTubeWebhookSettings.objects.get(event=event).token
        log = event.logged_actions().get(
            action_type="pretalx_youtube.webhook_token.rotated"
        )
    assert new_token != original
    assert log.display


@pytest.mark.django_db
def test_settings_rotate_creates_settings_if_missing(orga_client, event):
    with scope(event=event):
        YouTubeWebhookSettings.objects.filter(event=event).delete()
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    response = orga_client.post(url, data={"action": "rotate_token"}, follow=True)
    assert response.status_code == 200
    with scope(event=event):
        assert YouTubeWebhookSettings.objects.filter(event=event).exists()


@pytest.mark.django_db
def test_webhook_youtube_nocookie_url(
    client, event, webhook_settings, confirmed_submission
):
    response = _post_webhook(
        client,
        event,
        _payload(
            event,
            confirmed_submission,
            urls=["https://www.youtube-nocookie.com/embed/abcDEF12345"],
        ),
        token=webhook_settings.token,
    )
    assert response.status_code == 204
    with scope(event=event):
        link = YouTubeLink.objects.get(submission=confirmed_submission)
    assert link.video_id == VALID_VIDEO_ID


@pytest.mark.django_db
def test_webhook_youtube_shorts_url(
    client, event, webhook_settings, confirmed_submission
):
    response = _post_webhook(
        client,
        event,
        _payload(event, confirmed_submission, urls=["https://youtu.be/abcDEF12345"]),
        token=webhook_settings.token,
    )
    assert response.status_code == 204


@pytest.mark.django_db
def test_webhook_model_str(webhook_settings):
    assert "YouTubeWebhookSettings" in str(webhook_settings)


@pytest.mark.django_db
def test_webhook_rejects_youtube_com_without_video_id(
    client, event, webhook_settings, confirmed_submission
):
    response = _post_webhook(
        client,
        event,
        _payload(event, confirmed_submission, urls=["https://www.youtube.com/"]),
        token=webhook_settings.token,
    )
    assert response.status_code == 400


@pytest.mark.django_db
def test_find_submission_slug_wrong_prefix(event, confirmed_submission):
    with scope(event=event):
        payload = {
            "fahrplan": {
                "conference": event.slug,
                "id": None,
                "slug": "other-event-42-foo",
            }
        }
        assert _find_submission(event, payload) is None


@pytest.mark.django_db
def test_find_submission_slug_non_numeric_pk(event, confirmed_submission):
    with scope(event=event):
        payload = {
            "fahrplan": {
                "conference": event.slug,
                "id": None,
                "slug": f"{event.slug}-notanumber-foo",
            }
        }
        assert _find_submission(event, payload) is None


@pytest.mark.django_db
def test_api_delete(api_client, orga_user, event, youtube_link):
    submission = youtube_link.submission
    response = api_client.delete(
        f"/api/events/{event.slug}/p/youtube/{submission.code}/"
    )
    assert response.status_code == 204
    with scope(event=event):
        assert not YouTubeLink.objects.filter(submission=submission).exists()
        log = submission.logged_actions().get(
            action_type="pretalx_youtube.link.deleted"
        )
    assert log.person == orga_user
    assert log.display


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("user_fixture", "expected"),
    ((None, 401), ("outsider_user", 403), ("review_user", 403)),
)
@pytest.mark.parametrize(
    ("method", "path", "data"),
    (
        ("post", "", {"video_id": "newvid123"}),
        ("patch", "{code}/", {"video_id": "newvid123"}),
        ("delete", "{code}/", None),
        ("post", "import/", [{"video_id": "newvid123"}]),
    ),
)
def test_api_write_rejects_unauthorised_users(
    event, youtube_link, request, user_fixture, expected, method, path, data
):
    client = APIClient()
    if user_fixture:
        client.force_authenticate(user=request.getfixturevalue(user_fixture))
    code = youtube_link.submission.code
    if isinstance(data, dict):
        data = {**data, "submission": code}
    elif data:
        data = [{**row, "submission": code} for row in data]
    response = getattr(client, method)(
        f"/api/events/{event.slug}/p/youtube/{path.format(code=code)}",
        data=data,
        format="json",
    )
    assert response.status_code == expected
    with scope(event=event):
        assert YouTubeLink.objects.get(submission__code=code).video_id == "dQw4w9WgXcQ"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("filename", "content"),
    (("data.json", b"[{not json"), ("data.csv", b"submission,video_id\n\xff\xfe\n")),
)
def test_upload_unreadable_file(orga_client, event, slot, filename, content):
    url = reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug})
    upload = SimpleUploadedFile(filename, content)
    response = orga_client.post(
        url, data={"action": "upload", "file": upload}, follow=True
    )
    assert response.status_code == 200
    with scope(event=event):
        assert not YouTubeLink.objects.filter(submission=slot.submission).exists()


@pytest.mark.django_db
def test_settings_nav_entry_active_on_settings_page(orga_client, event):
    response = orga_client.get(reverse(SETTINGS_URL_NAME, kwargs={"event": event.slug}))
    [entry] = youtube_settings(sender=event, request=response.wsgi_request)
    assert entry["active"] is True
