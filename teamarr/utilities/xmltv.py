"""XMLTV generation utilities.

Converts Programme dataclasses to XMLTV format.
All times are output in the user's configured timezone.
"""

from xml.etree.ElementTree import Element, SubElement, indent, tostring

from teamarr.core import Programme
from teamarr.utilities.art_url import apply_art_base_url
from teamarr.utilities.tz import format_datetime_xmltv, to_user_tz

__all__ = ["apply_art_base_url", "programmes_to_xmltv"]


def programmes_to_xmltv(
    programmes: list[Programme],
    channels: list[dict],
    generator_name: str = "Teamarr",
    generator_url: str | None = None,
    art_base_url: str = "",
) -> str:
    """Generate XMLTV XML from programmes.

    All times are converted to the user's configured timezone.

    Args:
        programmes: List of Programme objects
        channels: List of channel dicts with 'id', 'name', 'icon' keys
        generator_name: Generator info for XML header
        generator_url: Generator URL for XML header

    Returns:
        XMLTV XML string
    """
    root = Element("tv")
    root.set("generator-info-name", generator_name)
    if generator_url:
        root.set("generator-info-url", generator_url)

    # Add all channels first
    for channel in channels:
        _add_channel(root, channel, art_base_url)

    # Sort programmes by channel ID, then by start time (XMLTV standard convention)
    sorted_programmes = sorted(programmes, key=lambda p: (p.channel_id, p.start))
    for programme in sorted_programmes:
        _add_programme(root, programme, art_base_url)

    # Compact output on purpose: per-channel/per-group XMLTV is stored in the
    # DB and re-parsed at merge time, where the final document is indented
    # once. Pretty-printing here would be thrown away (and the old minidom
    # round-trip held string + DOM + pretty copy simultaneously per group).
    return tostring(root, encoding="unicode")


def _add_channel(root: Element, channel: dict, art_base_url: str = "") -> None:
    """Add a channel element to the TV root."""
    chan_elem = SubElement(root, "channel")
    chan_elem.set("id", channel["id"])

    name_elem = SubElement(chan_elem, "display-name")
    name_elem.text = channel["name"]

    icon = apply_art_base_url(channel.get("icon"), art_base_url)
    if icon:
        icon_elem = SubElement(chan_elem, "icon")
        icon_elem.set("src", icon)


def _add_programme(root: Element, programme: Programme, art_base_url: str = "") -> None:
    """Add a programme element to the TV root."""
    from xml.etree.ElementTree import Comment

    prog_elem = SubElement(root, "programme")
    prog_elem.set("start", format_datetime_xmltv(programme.start))
    prog_elem.set("stop", format_datetime_xmltv(programme.stop))
    prog_elem.set("channel", programme.channel_id)

    # Add filler type comment for analysis (V1 compatibility)
    if programme.filler_type:
        prog_elem.append(Comment(f"teamarr:filler-{programme.filler_type}"))

    title_elem = SubElement(prog_elem, "title")
    title_elem.set("lang", "en")
    title_elem.text = programme.title

    if programme.subtitle:
        sub_elem = SubElement(prog_elem, "sub-title")
        sub_elem.set("lang", "en")
        sub_elem.text = programme.subtitle

    if programme.description:
        desc_elem = SubElement(prog_elem, "desc")
        desc_elem.set("lang", "en")
        desc_elem.text = programme.description

    # Add date tag if enabled (YYYYMMDD format in user's timezone)
    flags = programme.xmltv_flags or {}
    if flags.get("date"):
        date_elem = SubElement(prog_elem, "date")
        local_start = to_user_tz(programme.start)
        date_elem.text = local_start.strftime("%Y%m%d")

    # Add categories
    for cat in programme.categories:
        cat_elem = SubElement(prog_elem, "category")
        cat_elem.set("lang", "en")
        cat_elem.text = cat

    icon = apply_art_base_url(programme.icon, art_base_url)
    if icon:
        icon_elem = SubElement(prog_elem, "icon")
        icon_elem.set("src", icon)

    # Add video element if enabled (only for non-filler programmes)
    # Note: Teamarr does not detect actual stream resolution - this is user-configured
    video = programme.xmltv_video or {}
    if video.get("enabled") and not programme.filler_type:
        video_elem = SubElement(prog_elem, "video")
        if video.get("quality"):
            SubElement(video_elem, "quality").text = video["quality"]

    # Add new tag if enabled (only for non-filler programmes)
    if flags.get("new") and not programme.filler_type:
        SubElement(prog_elem, "new")

    # Add live tag if enabled (only for non-filler programmes)
    if flags.get("live") and not programme.filler_type:
        SubElement(prog_elem, "live")


def merge_xmltv_content(
    xmltv_contents: list[str],
    generator_name: str = "Teamarr",
    generator_url: str | None = None,
) -> str:
    """Merge multiple XMLTV content strings into one.

    Combines channels and programmes from multiple sources,
    removing duplicates by channel ID. Output follows XMLTV standard
    convention: all channels first, then programmes sorted by channel.

    Args:
        xmltv_contents: List of XMLTV XML strings
        generator_name: Generator info for XML header
        generator_url: Generator URL for XML header

    Returns:
        Merged XMLTV XML string
    """
    import xml.etree.ElementTree as ET

    root = Element("tv")
    root.set("generator-info-name", generator_name)
    if generator_url:
        root.set("generator-info-url", generator_url)

    seen_channels: set[str] = set()
    # (channel, start, stop)
    seen_programmes: set[tuple[str | None, str | None, str | None]] = set()
    all_programmes: list[Element] = []

    for content in xmltv_contents:
        if not content or not content.strip():
            continue

        try:
            source = ET.fromstring(content)

            # Collect channels (skip duplicates)
            for channel in source.findall("channel"):
                channel_id = channel.get("id")
                if channel_id and channel_id not in seen_channels:
                    seen_channels.add(channel_id)
                    root.append(channel)

            # Collect programmes (skip duplicates, defer appending)
            for programme in source.findall("programme"):
                channel_id = programme.get("channel")
                start = programme.get("start")
                stop = programme.get("stop")

                key = (channel_id, start, stop)
                if key not in seen_programmes:
                    seen_programmes.add(key)
                    all_programmes.append(programme)

        except ET.ParseError:
            continue

    # Sort programmes by channel ID, then by start time (XMLTV standard convention)
    all_programmes.sort(key=lambda p: (p.get("channel", ""), p.get("start", "")))
    for programme in all_programmes:
        root.append(programme)

    # Single prettify for the whole document — in-place on the existing tree,
    # no second parse (the old minidom round-trip was the generation pipeline's
    # peak-memory hotspot on large guides).
    indent(root, space="  ")
    return tostring(root, encoding="unicode")


def strip_channels(xmltv_content: str, channel_ids: set[str]) -> tuple[str, int]:
    """Remove the given channels and their programmes from an XMLTV document.

    Returns the document and the number of elements removed. Content that does
    not parse, or holds none of the ids, comes back unchanged with 0.
    """
    import xml.etree.ElementTree as ET

    if not channel_ids or not any(cid in xmltv_content for cid in channel_ids):
        return xmltv_content, 0
    try:
        root = ET.fromstring(xmltv_content)
    except ET.ParseError:
        return xmltv_content, 0

    doomed = [
        el
        for el in root
        if (el.tag == "channel" and el.get("id") in channel_ids)
        or (el.tag == "programme" and el.get("channel") in channel_ids)
    ]
    if not doomed:
        return xmltv_content, 0
    for el in doomed:
        root.remove(el)
    indent(root, space="  ")
    return tostring(root, encoding="unicode"), len(doomed)
