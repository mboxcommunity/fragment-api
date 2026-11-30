"""Build privacy.html + terms.html for the Fragment API web, reusing the
docs.html shell (head/style/nav) so the design matches exactly.

Text basis: the professional rewrite produced in the owner's legal
review (2026-11-30), with the placeholders filled by his decisions:
operator = MBOX Community; governing law undecided (support-first
dispute wording, no jurisdiction named); USDT fee = ledger-accrued,
settled periodically; refunds = case-by-case; contact = Telegram only
(@PICKEY0). Retention is stated as purpose-based — no fixed period is
promised, because the service keeps order records for accounting and
reconciliation without a scheduled deletion process."""
import os

HERE = os.path.dirname(os.path.abspath(__file__))
docs = open(os.path.join(HERE, "docs.html")).read()

marker = '<div class="wrap">'
head = docs.split(marker)[0] + marker + "\n"
head = head.replace("<title>Docs — Fragment API</title>", "<title>{TITLE}</title>")
head = head.replace(
    '<meta name="description" content="Fragment API documentation: '
    'authentication, endpoints, errors, and the local-signing Python SDK.">',
    '<meta name="description" content="{DESC}">')

FOOTER = ('<footer>© 2026 MBOX Community. All rights reserved. '
          'Fragment API by MBOX Community. Independent service — not '
          'affiliated with Telegram or Fragment. · '
          '<a href="/privacy">Privacy</a> · <a href="/terms">Terms</a>'
          '</footer>\n</div>\n</body>\n</html>\n')

SUPPORT = '<a href="https://t.me/PICKEY0">Support on Telegram</a>'

PRIVACY = """
  <h1>Privacy Policy</h1>
  <p>Effective date: 30 November 2026 · Last updated: 30 November 2026</p>

  <h2>1. Introduction</h2>
  <p>Fragment API is operated by <b>MBOX Community</b> ("we", "us", or "the Service"). This Privacy Policy explains what information we collect and process when you use Fragment API, how that information is used and stored, and what choices are available to you.</p>
  <p>Fragment API is an independent service and is not affiliated with, endorsed by, or operated by Telegram, Fragment, or TON.</p>

  <h2>2. Information we collect</h2>
  <h3>2.1 Fragment session credentials</h3>
  <p>To establish a session, you provide the following Fragment session cookies: <code>stel_ssid</code>, <code>stel_dt</code>, <code>stel_token</code>. These credentials are processed to establish and operate your Fragment API session.</p>
  <h3>2.2 Public TON wallet information</h3>
  <p>We process publicly available wallet information required to prepare and verify transactions, including your wallet address, public key, and wallet StateInit. We do not request or collect your wallet seed phrase, mnemonic phrase, or private keys.</p>
  <h3>2.3 Order information</h3>
  <p>When you submit an order, we process information necessary to execute and track that order, including: product and service type; recipient username; purchase amounts and payment currency; relevant wallet addresses; an optional webhook URL (<code>callback_url</code>); the transaction hash, when submitted; and the order status and associated service fees.</p>
  <h3>2.4 Operational information</h3>
  <p>We also process limited operational information necessary to operate, maintain, and protect the Service, such as technical logs and system data required for security and troubleshooting.</p>

  <h2>3. Information we never collect</h2>
  <p>We do not request, receive, or store: wallet seed phrases; mnemonic phrases; wallet private keys. No Fragment API endpoint is designed to accept these credentials.</p>
  <p>Payment transactions are prepared by the Service and verified and signed locally by your SDK on your own device. The Service does not hold your wallet's private keys and has no direct authority to sign transactions on your behalf.</p>

  <h2>4. How Fragment cookies are stored</h2>
  <p>Fragment session cookies are held <b>in server memory only</b> for the lifetime of the associated session, and are not stored in a persistent database. We do not write these cookies to persistent storage or include them in application logs.</p>
  <p>Customer identity is derived using <b>HMAC-SHA256</b> with a server-side secret. This produces a pseudonymous customer identity without storing the original cookies in a database. The HMAC secret is kept separately from customer records and is not disclosed to users or third parties.</p>
  <p>Rotating your Fragment cookies changes the derived customer identity, and sessions based on the old cookies must be re-established.</p>

  <h2>5. Order records and retention</h2>
  <p>We retain order information for as long as reasonably necessary to: display order status; reconcile uncertain or ambiguous transactions; maintain accurate transaction and fee records; investigate technical issues and prevent abuse; and comply with applicable legal obligations. Order records may include product details, amounts, status, wallet addresses, transaction hashes, and service fees.</p>
  <p>Operational logs are retained only for the period reasonably necessary for security, troubleshooting, and operational purposes.</p>
  <p>Public TON blockchain transactions are independently recorded by the blockchain network. These records cannot be altered or deleted by us.</p>

  <h2>6. How we use information</h2>
  <p>We use the information described in this Policy to: establish and maintain Fragment API sessions; prepare and process purchase requests; verify transaction information; monitor order status; deliver order notifications through optional webhooks; maintain internal accounting and operational records; detect abuse, fraud, and security threats; respond to support requests; and meet applicable legal requirements. We do not use customer information for unrelated marketing purposes.</p>

  <h2>7. Sharing of information</h2>
  <p>We do not sell your personal information or share it for third-party marketing. Information may be transmitted to the following services when necessary to fulfil your request:</p>
  <ul>
    <li><b>Fragment</b> — to prepare and process purchases under your own Fragment account.</li>
    <li><b>TON Network</b> — to broadcast signed transactions and retrieve public blockchain information.</li>
    <li><b>tonapi</b> — to retrieve wallet balances, transaction information, and relevant on-chain state.</li>
    <li><b>Your webhook endpoint</b> — if you configure a webhook, relevant order events may be delivered to the URL you provide.</li>
  </ul>
  <p>We may also disclose information where required by applicable law or a valid legal request.</p>

  <h2>8. Security</h2>
  <p>We implement technical and operational safeguards designed to protect information processed by the Service, including: in-memory handling of Fragment session cookies; HMAC-SHA256 pseudonymous customer identification; separation of session credentials from order records; local wallet transaction signing; transaction verification and reconciliation; and access controls and operational monitoring. No online service can guarantee absolute security. We continuously review and improve our safeguards.</p>

  <h2>9. Your choices and rights</h2>
  <p>You may terminate the Service's access to your Fragment account by signing out of Fragment or rotating your Fragment cookies. Sessions expire automatically within 24 hours at most.</p>
  <p>You may contact us to: ask what order information we retain; request correction of inaccurate records where applicable; and request deletion of eligible order records, subject to legal, accounting, security, and legitimate operational requirements. Information already recorded on the public TON blockchain cannot be removed by us.</p>

  <h2>10. Third-party services</h2>
  <p>Fragment API depends on independent third-party systems, including Fragment, the TON network, and tonapi. Their privacy practices, availability, security, and operational policies are governed by their respective terms and policies. We are not responsible for the independent privacy practices of these third-party services.</p>

  <h2>11. Changes to this policy</h2>
  <p>We may update this Privacy Policy when our services, technical architecture, or legal obligations change. The updated version will be published on this page with a revised effective date. Your continued use of the Service after an update constitutes acceptance only to the extent permitted by applicable law.</p>

  <h2>12. Contact</h2>
  <p>For privacy-related questions, data requests, or other concerns:<br>
  Operator: MBOX Community<br>
  Support: __SUPPORT__</p>

"""

TERMS = """
  <h1>Terms of Service</h1>
  <p>Effective date: 30 November 2026 · Last updated: 30 November 2026</p>

  <h2>1. Introduction and acceptance</h2>
  <p>Fragment API is operated by <b>MBOX Community</b> ("we", "us", or the "Service"). These Terms of Service govern your access to and use of Fragment API. By accessing or using the Service, you agree to these Terms. If you do not agree, you must not use the Service.</p>
  <p>Fragment API is an independent third-party service. It is not affiliated with, endorsed by, or operated by Telegram, Fragment, or TON.</p>

  <h2>2. Description of the service</h2>
  <p>Fragment API provides programmatic access to supported purchase operations through your own Fragment account, including: Telegram Stars purchases; Telegram Premium purchases; Fragment collectible username operations; Fragment collectible +888 number operations; Fragment Gifts; and Telegram Ads credit recharges through Fragment.</p>
  <p>All purchases are processed under <b>your own Fragment account</b> (KYC mode). The Service does not fulfil orders through its own Fragment account or another customer's account. The availability of individual products and operations depends on Fragment and other relevant third-party services.</p>

  <h2>3. Non-custodial wallet architecture</h2>
  <p>Fragment API uses a local transaction-signing model. The Service prepares payment transactions. Your SDK verifies and signs the transactions locally on your own device. We never request or receive your wallet seed phrase or mnemonic phrase; we never request or receive your wallet private keys; we do not hold your wallet funds; and we do not have direct authority to sign transactions using your private keys.</p>
  <p>A payment is authorized only when you verify, sign, and submit the transaction using your own wallet. You are responsible for reviewing each transaction before signing. Fragment API is non-custodial with respect to wallet funds and private keys: users retain control of their wallet funds and private keys at all times.</p>

  <h2>4. Fragment session credentials</h2>
  <p>To use the Service, you must provide valid Fragment session cookies. These cookies grant access to your Fragment session and must be treated as confidential credentials. You are responsible for keeping your Fragment cookies secure, using the Service only with accounts you are authorized to access, avoiding disclosure of your cookies to unauthorized persons, and rotating compromised cookies promptly.</p>
  <p>Anyone who obtains valid session cookies may be able to access the associated Fragment session until those cookies expire or are rotated. Fragment API sessions have a maximum lifetime of 24 hours.</p>

  <h2>5. Fees and pricing</h2>
  <p>Fragment API charges a flat service fee of <b>0.01%</b> of the purchase amount. The fee applies only to successful purchases. No service fee is charged for failed orders or NFT transfers.</p>
  <h3>5.1 TON payments</h3>
  <p>For TON-denominated purchases, the service fee is included as a separate payment leg within the same transaction. You should verify the purchase amount and service fee before signing.</p>
  <h3>5.2 USDT payments</h3>
  <p>For USDT-denominated purchases, the service fee is recorded and accrued in the order ledger and settled periodically. The accrued fee and its settlement are visible on your order records; no USDT fee is collected in any other way.</p>
  <h3>5.3 Pricing transparency</h3>
  <p>The Service follows a simple flat-fee model: <b>Simple Pricing. One Rate. All Services.</b> The applicable fee is presented clearly before transaction authorization. Network fees and third-party charges, where applicable, are separate from the Fragment API service fee.</p>

  <h2>6. Orders and transaction processing</h2>
  <p>An order that has been prepared by the Service is not a completed purchase. A purchase becomes authorized for submission only after you have verified and signed the transaction using your own wallet. You are responsible for verifying the recipient username, product or service, purchase amount, payment currency, destination wallet address, service fee, and transaction details, and for configuring reasonable spending limits in your SDK.</p>
  <h3>6.1 Transaction finality</h3>
  <p>Once a transaction has been broadcast and confirmed on the TON blockchain, it is irreversible at the blockchain level. We cannot recall or reverse a confirmed blockchain transaction.</p>
  <h3>6.2 Ambiguous transactions</h3>
  <p>If the outcome of a transaction becomes uncertain after broadcast, the order may be marked as <b>ambiguous</b>. An ambiguous transaction will not be automatically resubmitted. Before taking further action, the transaction must be reconciled using its order ID, transaction hash, and on-chain status. This procedure is intended to prevent duplicate payments.</p>

  <h2>7. Refunds and order disputes</h2>
  <p>Blockchain transactions that have achieved finality cannot be reversed by the Service. However, this does not mean that every unsuccessful purchase is automatically non-refundable. If an order fails, remains incomplete, or produces an uncertain outcome, it will be handled under this dispute procedure: contact __SUPPORT__ with your order id, and we will investigate the order and determine the appropriate remedy on a case-by-case basis. Where a payment has been received but the requested service has not been delivered, we will investigate and determine the appropriate remedy. No refund or compensation is guaranteed for a successfully completed and irreversible purchase merely because of a change of mind. Nothing in this section removes any consumer rights that cannot lawfully be excluded.</p>

  <h2>8. Your responsibilities</h2>
  <p>You are responsible for: maintaining a valid Fragment account; complying with Fragment and Telegram terms; complying with applicable laws and regulations; protecting your Fragment session cookies; verifying transaction details before signing; configuring appropriate spending limits; providing accurate recipient and order information; and maintaining the security of your own wallet and SDK environment. You must not use the Service to conduct unlawful transactions or activities.</p>

  <h2>9. Acceptable use</h2>
  <p>You must not: use the Service for unlawful purposes; attempt unauthorized access to systems or accounts; abuse, overload, or interfere with the Service; bypass rate limits or protective controls; exploit vulnerabilities; submit malicious or unauthorized requests; or use the Service to violate third-party rights or applicable laws. We may restrict or suspend access where reasonably necessary to protect the Service, its infrastructure, or other users.</p>

  <h2>10. Suspension and termination</h2>
  <p>We may temporarily suspend or terminate access where: we detect suspected abuse or unauthorized activity; security risks require immediate intervention; you materially violate these Terms; a third-party service prevents continued operation; or we are required to do so by applicable law. Where reasonably possible, we will communicate relevant suspension information. Suspension does not automatically cancel an already broadcast transaction or eliminate existing order obligations.</p>

  <h2>11. Third-party services</h2>
  <p>Fragment API relies on third-party infrastructure, including Fragment, Telegram, the TON blockchain, and tonapi. These services operate independently and remain outside our direct control. We do not guarantee their continuous availability, uninterrupted operation, or unchanged functionality. You remain responsible for complying with their applicable terms and requirements.</p>

  <h2>12. Availability and service changes</h2>
  <p>We aim to maintain reliable service availability but do not guarantee uninterrupted access. The Service may experience maintenance, outages, network delays, upstream restrictions, or other technical limitations. We may modify, suspend, or discontinue features when reasonably necessary for operational, technical, or legal reasons.</p>

  <h2>13. Disclaimer of warranties</h2>
  <p>To the maximum extent permitted by applicable law, the Service is provided on an "as is" and "as available" basis. We do not guarantee: continuous or uninterrupted availability; that third-party systems will remain operational; that third-party services will not change their requirements; that every submitted order will be fulfilled successfully; or that blockchain transactions can be reversed. Nothing in these Terms excludes warranties or obligations that cannot lawfully be excluded.</p>

  <h2>14. Limitation of liability</h2>
  <p>To the maximum extent permitted by applicable law, our liability for claims arising from affected orders is limited to the service fees paid for those orders. This limitation does not apply where liability cannot legally be limited or excluded. Nothing in these Terms limits rights or remedies available to consumers under mandatory applicable law.</p>
  <p>We are not responsible for losses arising solely from: incorrect recipient details provided by you; unauthorized disclosure of your Fragment cookies; compromised wallet credentials on your device; incorrect transactions approved and signed by you; or third-party network failures beyond our reasonable control. This section does not exclude liability for our own legally actionable misconduct.</p>

  <h2>15. Privacy</h2>
  <p>Your use of Fragment API is also governed by our <a href="/privacy">Privacy Policy</a>. The Privacy Policy explains how session credentials, wallet information, order records, and operational information are handled. By using the Service, you acknowledge that you have had the opportunity to review the Privacy Policy.</p>

  <h2>16. Changes to these terms</h2>
  <p>We may update these Terms to reflect changes to the Service, technology, business operations, or applicable legal requirements. Updated Terms will be published with a revised effective date. Where required by applicable law, we will provide notice or obtain renewed consent.</p>

  <h2>17. Dispute resolution</h2>
  <p>Disputes arising from the use of the Service should first be submitted through the official support channel (__SUPPORT__) for review and resolution, and both sides will try in good faith to resolve them there. Nothing in this section prevents either party from exercising rights or remedies available under mandatory applicable law.</p>

  <h2>18. Operator and contact information</h2>
  <p>Service: Fragment API<br>
  Operator: MBOX Community<br>
  Official support: __SUPPORT__</p>
  <p>By continuing to use Fragment API, you acknowledge these Terms of Service.</p>

"""

for fname, title, desc, body in (
    ("privacy.html", "Privacy Policy — Fragment API",
     "Fragment API privacy policy: what the service receives, what it "
     "never receives (wallet seeds), and how Fragment cookies and order "
     "records are handled.", PRIVACY),
    ("terms.html", "Terms of Service — Fragment API",
     "Fragment API terms of service: local signing and no custody, the "
     "flat 0.01% fee on successful purchases, order finality, refunds "
     "and disputes.", TERMS),
):
    html = head.replace("{TITLE}", title).replace("{DESC}", desc)
    html += body.replace("__SUPPORT__", SUPPORT) + FOOTER
    with open(os.path.join(HERE, fname), "w") as f:
        f.write(html)
    print("wrote", fname, len(html))
