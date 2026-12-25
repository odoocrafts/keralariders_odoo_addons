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
