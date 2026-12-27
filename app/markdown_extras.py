"""
Custom markdown2 extras for PieFed
"""
import re
from markdown2 import Extra, Stage


def _quoted(value: str) -> str:
    """`value` safe inside a double-quoted attribute: a '"' in the alt text, a width or a url would close the attribute
    and turn the rest into attributes of the author's choosing, and a '>' would hide the tag's marker from
    apply_enhanced_image_attributes, which reads a tag up to its first '>'. '&' is left for markdown2 and the HTML
    parser to read, so output for markdown holding none of '"', '<' and '>' is unchanged (allowlist_html writes '<' and
    '>' in an attribute as &lt; and &gt; whichever way they arrive)."""
    return value.replace('"', '&quot;').replace('<', '&lt;').replace('>', '&gt;')


class EnhancedImages(Extra):
    """
    Enhances markdown image syntax to support additional attributes like alignment and dimensions.

    Syntax: ![alt text :: align-left width=200px height=150px](image_url)
    Or with thumbnail: ![alt text :: align-left width=200px](thumbnail.jpg, fullsize.jpg)

    Supported attributes:
    - align-left, align-right, align-center: Sets align attribute
    - width=VALUE: Sets width attribute (supports px, %, em, etc.)
    - height=VALUE: Sets height attribute (supports px, %, em, etc.)
    - class=VALUE: Adds CSS class(es)

    Examples:
        ![A cat :: align-left width=200px](cat.jpg)
        -> <img src="cat.jpg" alt="A cat" align="left" width="200px" />

        ![Logo :: align-center width=50%](logo.png)
        -> <img src="logo.png" alt="Logo" align="center" width="50%" />

        ![Cat :: width=200px](thumb.jpg, full.jpg)
        -> <a href="full.jpg"><img src="thumb.jpg" alt="Cat" width="200px" /></a>
    """

    name = 'enhanced-images'
    # Run BEFORE LINKS stage to process markdown syntax
    order = (Stage.LINKS,), ()

    # Regex to find markdown image syntax with :: separated attributes
    # Matches: ![alt text :: attributes](url) or ![alt text :: attributes](url "title")
    # Matches: ![alt text :: attributes](url) or ![alt text :: attributes](url "title"). Built to run in linear time: a
    # plain pattern retries every later '::' before the ']' and scans on from every '![', which takes seconds on 16 KiB
    # of '![' + '::'. What cannot match after the first '::' cannot after a later one either, so the alt text and its
    # '::' are an atomic group. A start that fails dooms every later start before the same ']', and when no ')' follows
    # that ']' it dooms every later start: the two last alternatives (no groups; _process_markdown_image gives them back
    # unchanged) skip that far.
    _md_img_with_attrs_re = re.compile(
        r'!\[(?>([^\]]*?)\s*::)\s*([^\]]+?)\]'  # ![alt text :: attributes]
        r'\(([^\)]+?)\)'  # (url) or (url "title")
        r'|!\[[^\]]*+\]\([^)]*\Z'  # no ')' anywhere after: no later image can close
        r'|!\[[^\]]*',  # every start before this ']' fails as this one did
        re.MULTILINE
    )

    def test(self, text):
        """Only run if there are markdown images with :: delimiter"""
        return '![' in text and '::' in text

    def run(self, text):
        """
        Process markdown image syntax and convert to temporary placeholder that
        will be converted to proper HTML by markdown2's link processing.
        """
        return self._md_img_with_attrs_re.sub(self._process_markdown_image, text)

    def _process_markdown_image(self, match: re.Match) -> str:
        """Process a single markdown image and extract custom attributes"""
        if match.lastindex is None:
            return match.group(0)  # a skip alternative: no image here
        alt_text = match.group(1).strip()
        attrs_string = match.group(2).strip()
        url_and_title = match.group(3).strip()

        # Check if there are two URLs (thumbnail, fullsize)
        # Split by comma, but be careful about titles with commas
        full_url = None
        if ',' in url_and_title:
            # Check if there's a quoted title
            title_match = re.search(r'"([^"]*)"', url_and_title)
            if title_match:
                # Extract the title and remove it temporarily
                title = title_match.group(0)
                url_part = url_and_title.replace(title, '').strip()
                if ',' in url_part:
                    # Two URLs present
                    urls = [u.strip() for u in url_part.split(',', 1)]
                    url_and_title = f"{urls[0]} {title}"
                    full_url = urls[1]
            else:
                urls = [u.strip() for u in url_and_title.split(',', 1)]
                url_and_title = urls[0]
                full_url = urls[1]

        # Parse custom attributes
        custom_attrs = {}

        # Process alignment
        if 'align-left' in attrs_string:
            custom_attrs['align'] = 'left'
        elif 'align-right' in attrs_string:
            custom_attrs['align'] = 'right'
        elif 'align-center' in attrs_string:
            custom_attrs['align'] = 'center'

        # Process width attribute: width=200px, width=50%, etc.
        width_match = re.search(r'width\s*=\s*([^\s]+)', attrs_string)
        if width_match:
            custom_attrs['width'] = width_match.group(1)

        # Process height attribute
        height_match = re.search(r'height\s*=\s*([^\s]+)', attrs_string)
        if height_match:
            custom_attrs['height'] = height_match.group(1)

        # Process class attribute
        class_match = re.search(r'class\s*=\s*["\']?([^"\'\s]+)["\']?', attrs_string)
        if class_match:
            custom_attrs['class'] = class_match.group(1)

        # Store the attributes in the Markdown instance for later retrieval
        # Create a unique marker using a counter to ensure uniqueness
        if not hasattr(self.md, '_enhanced_images_counter'):
            self.md._enhanced_images_counter = 0
        self.md._enhanced_images_counter += 1
        marker_id = f"enhanced-img-{self.md._enhanced_images_counter}"

        # Store in markdown instance
        if not hasattr(self.md, '_enhanced_images_attrs'):
            self.md._enhanced_images_attrs = {}
        self.md._enhanced_images_attrs[marker_id] = {
            'attrs': custom_attrs,
            'full_url': full_url
        }

        # Return raw HTML instead of markdown so we can control the output exactly
        # Parse title if present
        title_match = re.search(r'"([^"]*)"', url_and_title)
        title_attr = f' title="{_quoted(title_match.group(1))}"' if title_match else ''

        # Get the URL (first part before any title)
        # A blank url (only spaces, or nothing before the comma) has no first word: src="", as for a bare title.
        url = url_and_title.split('"')[0].strip() if '"' in url_and_title else (url_and_title.split() or [''])[0]

        # Create the HTML and hash it to protect from smarty-pants and other processing
        # Use double quotes since the HTML is protected by hashing
        html = f'<img src="{_quoted(url)}" alt="{_quoted(alt_text)}"{title_attr} data-enhanced-img="{marker_id}" />'
        # Use markdown2's hashing to protect the HTML from further processing (especially smarty-pants)
        return self.md._hash_span(html)


# Post-process function to be called manually after markdown2.markdown()
# This is needed because hashed HTML doesn't get processed by extras after unhashing
def apply_enhanced_image_attributes(html: str, md_instance) -> str:
    """
    Apply stored enhanced image attributes to HTML output.
    Call this after markdown2.markdown() to add custom attributes to enhanced images.
    """
    if not hasattr(md_instance, '_enhanced_images_attrs'):
        return html

    def add_attrs(match):
        if match.lastindex is None:
            return match.group(0)  # the skip alternative: no enhanced image in this tag
        attrs_str = match.group(1)
        closing = match.group(2)

        # Extract marker ID
        marker_match = re.search(r'data-enhanced-img="([^"]+)"', attrs_str)
        if not marker_match:
            return match.group(0)

        marker_id = marker_match.group(1)
        stored_data = md_instance._enhanced_images_attrs.get(marker_id, {})
        custom_attrs = stored_data.get('attrs', {})
        full_url = stored_data.get('full_url')

        # Remove data-enhanced-img attribute
        new_attrs = re.sub(r'\s*data-enhanced-img="[^"]+"', '', attrs_str)

        # Add custom attributes
        for attr_name, attr_value in custom_attrs.items():
            new_attrs += f' {attr_name}="{_quoted(attr_value)}"'

        img_tag = f'<img {new_attrs}{closing}'

        # Wrap in anchor if needed
        if full_url:
            return f'<a href="{_quoted(full_url)}">{img_tag}</a>'
        return img_tag

    return _ENHANCED_IMG_TAG_RE.sub(add_attrs, html)


# An <img> tag with a data-enhanced-img attribute, as <img\s+([^>]*?data-enhanced-img=[^>]*?)(/?>) would match it, but
# in linear time: that pattern takes seconds on 64 KiB of '<img '. No retry can succeed where the first try failed, so
# the spaces are possessive and the first attribute atomic; a tag that fails dooms every '<img' before its '>', which
# the skip alternative (no groups) consumes.
_ENHANCED_IMG_TAG_RE = re.compile(r'<img\s++((?>[^>]*?data-enhanced-img=)[^>]*?)(/?>)|<img\s+[^>]*', re.IGNORECASE)


# Register the extra for markdown2
EnhancedImages.register()
