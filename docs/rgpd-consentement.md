# RGPD — Consentement et transmission des coordonnées (Marketplace)

Document de référence pour la logique métier implémentée dans `agent.py`
(flux `/api/client/request`, `/api/artisans/public/<id>/requests`,
`/api/create-payment-intent`, webhooks Stripe) et `pro_routes.py`.

## 1. Les quatre notions distinctes

| Notion | Couvert par `consentement_coordonnees` ? |
|---|---|
| Information sur le traitement des données (art. 13/14 RGPD) | Non — information affichée par le frontend au moment de la soumission |
| Autorisation de **transmettre les coordonnées** (nom + téléphone) à des artisans partenaires payants | **Oui** — c'est précisément ce que porte le drapeau `consentement_coordonnees` |
| Autorisation de **prospection commerciale téléphonique** | Non — nécessite une autorisation distincte, non implémentée |
| Autorisation de **prospection électronique** (email/SMS/WhatsApp marketing) | Non — nécessite une autorisation distincte, non implémentée |

Le drapeau ne vaut donc JAMAIS autorisation de démarchage.

## 2. Catégories de leads et bases juridiques

### Lead « directe » (`/api/artisans/public/<id>/requests`)
- Le client cible volontairement un artisan et coche la case de consentement.
- Soumission refusée (400) sans `consentement_coordonnees: true`.
- Preuve enregistrée : `consentement_coordonnees=true`, `consentement_at`,
  `consentement_version = "direct-request-v1"`, trace dans l'historique.
- Base : consentement explicite (art. 6.1.a).

### Lead « générale » (`/api/client/request`, chat IA — aussi canal WhatsApp/Infobip)
- La **demande elle-même** (description + ville) est le service rendu au client
  (mesures précontractuelles, art. 6.1.b) : elle est enregistrée même sans
  consentement de transmission.
- La **transmission des coordonnées** à des artisans tiers payants est un
  traitement distinct : elle exige une autorisation explicite.
  - Si `consentement_coordonnees: true` est fourni : coordonnées stockées,
    `consentement_at`, `consentement_version = "general-request-v1"`, trace
    historique (finalité `transmission_coordonnees_artisans`, destinataires
    `artisans_payants_marketplace`).
  - Si le drapeau est absent ou faux : la demande est enregistrée mais les
    coordonnées ne sont **pas stockées** (lead anonymisé : nom « Anonyme »,
    téléphone vide) et une trace d'information est enregistrée.
    Conséquence commerciale : le lead n'est **pas commercialisable** et le
    canal WhatsApp/Infobip produit des leads anonymisés non vendables sans
    autorisation — c'est le prix du durcissement RGPD.
- Texte de consentement versionné : `GENERAL_REQUEST_CONSENT_TEXT`
  (constante dans `agent.py`, version `general-request-v1`).

### Leads historiques (antérieurs au durcissement)
- `consentement_coordonnees=false` ou nul ⇒ **non commercialisables** et
  **accès aux coordonnées bloqués**, de façon conservative.
- Aucun faux consentement n'est créé pour les « réveiller » : la personne
  concernée doit être recontactée (via un canal où elle a initiative) pour  donner une autorisation datée et versionnée.

## 3. Contrôles implémentés

1. **Vente** : `/api/create-payment-intent` refuse (409) tout lead sans
   `consentement_coordonnees=true`. Backstop au webhook
   `payment_intent.succeeded` : paiement abouti sur un lead non autorisé ⇒
   **remboursement** (`lead_transmission_not_authorized`) et pas d'attribution.
   L'achat par un artisan ne vaut JAMAIS autorisation de la personne.
2. **Transmission** : `artisan_can_access_lead_contact` (agent.py) refuse
   l'accès aux coordonnées sans autorisation ; `/api/artisan/leads` et
   `/api/artisan/purchases` filtrent et **journalissent** le refus
   (`lead_access_logs.refuse=true` + `motif`, warning applicatif).
3. **Notifications/emails aux artisans** : les contenus qui mentionnent
   nom/téléphone client (`lead_purchased`, `direct_request`, `status_change`,
   `relance_artisan`, `avis_request`, `lead_purchased` email, `relance_devis`)
   sont anonymisés (« un client ») sans autorisation.
4. **Preview publique** : aucune donnée personnelle dans les previews
   (inchangé).

## 4. Limites et bases non implémentées

- Aucune autre base juridique que le consentement explicite n'est implémentée
  pour la transmission des coordonnées (intérêt légitime, contrat, etc.).
  Les activer exigerait une analyse documentée (AIPD le cas échéant) — non
  faite ici.
- La route admin `/api/admin/leads` donne aux opérateurs (`domaine
  responsable de traitement`, protégé par `ADMIN_SECRET`) l'accès complet ;
  elle n'est pas soumise au drapeau de consentement (accès opérateur pour
  support/litiges, journalisé par les logs admin).
- Les messages envoyés **au client lui-même** (relances, notifications client)
  ne sont pas soumis au drapeau : il s'agit du destinataire des données.
