/** Seller survey: website URL required only when they say Yes. */
(function () {
    'use strict';

    function ready(fn) {
        if (document.readyState === 'loading') {
            document.addEventListener('DOMContentLoaded', fn);
        } else {
            fn();
        }
    }

    ready(function () {
        var poster = document.getElementById('kx_survey_poster');
        var closeBtn = document.getElementById('kx_survey_poster_close');
        var posterKey = 'kx_survey_poster_closed';
        if (poster) {
            try {
                if (window.localStorage.getItem(posterKey) === '1') {
                    poster.hidden = true;
                }
            } catch (err) {
                // Private mode can block storage; the poster still shows.
            }
        }
        if (poster && closeBtn) {
            closeBtn.addEventListener('click', function (ev) {
                ev.preventDefault();
                ev.stopPropagation();
                poster.hidden = true;
                try {
                    window.localStorage.setItem(posterKey, '1');
                } catch (err) {
                    // Closing still hides the poster for this page.
                }
            });
        }

        var form = document.getElementById('seller_survey_form');
        if (!form) {
            return;
        }
        var survey = form.closest('.kx-survey');
        var yes = document.getElementById('has_website_yes');
        var no = document.getElementById('has_website_no');
        var input = document.getElementById('website_url');
        if (!yes || !no || !input) {
            return;
        }

        function syncWebsiteUrl() {
            var show = yes.checked;
            if (survey) {
                survey.classList.toggle('is-website-yes', show);
            }
            if (show) {
                input.setAttribute('required', 'required');
            } else {
                input.removeAttribute('required');
            }
        }

        yes.addEventListener('change', syncWebsiteUrl);
        no.addEventListener('change', syncWebsiteUrl);
        syncWebsiteUrl();

        form.addEventListener('submit', function (ev) {
            if (form.dataset.submitted === '1') {
                ev.preventDefault();
                return false;
            }
            form.dataset.submitted = '1';
            var btn = document.getElementById('seller_survey_submit_btn');
            if (btn) {
                btn.disabled = true;
                btn.classList.add('is-saving');
                btn.setAttribute('aria-busy', 'true');
            }
        });
    });
})();
