# The policy of what runs in Excel (nginx.conf, /excel/): the app's (headers.inc), with Office.js, which Microsoft serves
# from this address alone, and without the object store.
set $excel_policy "default-src 'self'; script-src 'self' https://officeapis.public.onecdn.static.microsoft; connect-src 'self' $csp_identity_provider; form-action 'none'; base-uri 'none'; object-src 'none'";
# The pages that Excel on the web shows the pane in. Microsoft publishes no list: these are its Office addresses, to be
# confirmed in a real Excel (docs/04-operations/excel-add-in.md).
set $excel_frames "https://*.officeapps.live.com https://*.sharepoint.com https://onedrive.live.com https://*.office.com https://*.cloud.microsoft";
