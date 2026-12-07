from django.dispatch import receiver
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from pretalx.agenda.signals import register_recording_provider
from pretalx.common.signals import activitylog_display
from pretalx.orga.signals import nav_event_settings


@receiver(
    register_recording_provider, dispatch_uid="pretalx_youtube_recording_provider"
)
def youtube_provider(sender, **kwargs):
    from .recording import YouTubeProvider  # noqa: PLC0415

    return YouTubeProvider(sender)


@receiver(nav_event_settings, dispatch_uid="pretalx_youtube_nav_settings")
def youtube_settings(sender, request, **kwargs):
    return [
        {
            "label": "YouTube",
            "url": reverse(
                "plugins:pretalx_youtube:settings", kwargs={"event": request.event.slug}
            ),
            "active": request.resolver_match.view_name
            == "plugins:pretalx_youtube:settings",
        }
    ]


@receiver(activitylog_display, dispatch_uid="pretalx_youtube_activitylog_display")
def youtube_activitylog_display(sender, activitylog, **kwargs):
    return {
        "pretalx_youtube.link.changed": _("The YouTube link has been modified."),
        "pretalx_youtube.link.deleted": _("The YouTube link has been removed."),
        "pretalx_youtube.webhook_token.rotated": _(
            "The YouTube webhook token has been regenerated."
        ),
    }.get(activitylog.action_type)
