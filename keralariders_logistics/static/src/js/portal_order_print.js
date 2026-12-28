/** Seller orders list: select visible rows and enable Print Selected. */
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
        function cookieValue(name) {
            var parts = document.cookie.split(';');
            for (var i = 0; i < parts.length; i++) {
                var part = parts[i].trim();
                if (part.indexOf(name + '=') === 0) {
                    return decodeURIComponent(part.substring(name.length + 1));
                }
            }
            return '';
        }

        var pending = '';
        try {
            pending = sessionStorage.getItem('kx_bulk_print_pending') || '';
            if (pending) {
                sessionStorage.removeItem('kx_bulk_print_pending');
            }
        } catch (e) {
            pending = '';
        }
        if (pending && cookieValue('kx_bulk_print_error')) {
            document.cookie = 'kx_bulk_print_error=; Max-Age=0; path=/my';
            if (!document.querySelector('.alert-danger')) {
                var alert = document.createElement('div');
                alert.className = 'alert alert-danger';
                alert.setAttribute('role', 'alert');
                alert.textContent = 'None of the selected orders can be printed. Draft, cancelled, and India Post orders still waiting for an article number were skipped.';
                var actions = document.querySelector('.kx-portal-order-actions');
                if (actions && actions.parentNode) {
                    actions.parentNode.insertBefore(alert, actions.nextSibling);
                }
            }
        }

        var selectAll = document.getElementById('kx-order-select-all');
        var printBtn = document.getElementById('kx-print-selected');
        if (!selectAll || !printBtn) {
            return;
        }

        function rowBoxes() {
            return Array.prototype.slice.call(
                document.querySelectorAll('.kx-order-select'));
        }

        function sync() {
            var boxes = rowBoxes();
            var checked = boxes.filter(function (box) { return box.checked; });
            printBtn.disabled = checked.length === 0;
            selectAll.checked = boxes.length > 0 && checked.length === boxes.length;
            selectAll.indeterminate = checked.length > 0 && checked.length < boxes.length;
        }

        selectAll.addEventListener('change', function () {
            rowBoxes().forEach(function (box) {
                box.checked = selectAll.checked;
            });
            sync();
        });

        rowBoxes().forEach(function (box) {
            box.addEventListener('change', sync);
        });
        sync();
    });
})();
