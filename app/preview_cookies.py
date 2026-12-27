"""What a theme customizer's preview (app.tokens.preview) needs before the app exists: its path, the environ key of its
nested request, and the WSGI middleware that drops cookies on its paths. No imports from the app, so create_app's module
can import it at the top.
"""
PREFIX = '/tokens/preview/'
ENVIRON = 'pyfedi.token_preview'   # the grant, in a preview's nested request


class DropPreviewCookies:
    """WSGI middleware: a preview request comes in with no cookies, so nothing of the visitor (their session, their
    UI or mode choices) is read; its response sets none."""

    def __init__(self, app):
        self.app = app

    def __call__(self, environ, start_response):
        if not environ.get('PATH_INFO', '').startswith(PREFIX):
            return self.app(environ, start_response)
        environ.pop('HTTP_COOKIE', None)

        def without_cookies(status, headers, exc_info=None):
            return start_response(status, [(name, value) for name, value in headers if name.lower() != 'set-cookie'],
                                  exc_info)
        return self.app(environ, without_cookies)
