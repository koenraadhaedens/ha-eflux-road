<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="custom_components/eflux_road/brand/dark_logo.png">
    <img alt="E-Flux by Road" src="custom_components/eflux_road/brand/logo.png" width="300">
  </picture>
</p>

# E-Flux by Road voor Home Assistant

Een community-integratie; geen officiële integratie van E-Flux by Road.

Start en volg je E-Flux (Road.io) laadsessies rechtstreeks vanuit Home Assistant. Ideaal voor het automatisch starten van laadsessies wanneer je je auto (zoals een Tesla) inplugt.

## Wat het doet

- **Sessie starten op afstand**: Start laadsessies op je gekoppelde E-Flux laadpaal (zoals een Alfen Eve) met je geconfigureerde laadpas.
- **Voorzichtige herhaling**: Een nieuwe poging volgt alleen wanneer E-Flux bevestigt dat het vorige verzoek is afgewezen. Een onzekere uitkomst blokkeert nieuwe verzoeken tot E-Flux de uitkomst toont. Verschijnt er binnen twee minuten geen nieuw startverzoek en is er geen actieve sessie, dan vervalt de blokkade. Een directe weigering (HTTP 4xx) zonder nieuw startverzoek blokkeert niet.
- **Sensoren & Statussen**:
  - `sensor.e_flux_laadpaal_connectorstatus`: Actuele connectorstatus (bijv. `AVAILABLE`, `PREPARING`, `CHARGING`, `OCCUPIED`).
  - `sensor.e_flux_laadpaal_actieve_sessies`: Aantal uit het MSP-overzicht, met minimaal één bij een expliciet actieve CPO-sessie op de gekozen connector. De bronnen worden niet opgeteld om dubbeltelling te voorkomen.
  - `sensor.e_flux_laadpaal_laatste_startstatus`: Status van het laatste startverzoek (`STARTING`, `COMPLETED`, `CANCELLED` met foutreden in attributen).
  - Laatste sessiestatus en oorspronkelijke startstatus van het gekozen laadpunt, plus het tijdstip van de laatste geslaagde E-Flux-update.
  - `sensor.e_flux_laadpaal_laatste_startverzoek`: Statusmelding van de startflow.
  - Energie, begintijd en laadstatus van de huidige sessie, via een gekoppelde remote-sessie of de nieuwste expliciet actieve CPO-sessie op de gekozen connector.
  - Gemaskeerde laadpas en passtatus, beschikbaarheid volgens E-Flux en maximaal laadvermogen wanneer bekend.
- **Bediening**:
  - Knop: `button.e_flux_laadpaal_start_laadsessie`
  - Knoppen voor stoppen en status verversen.
  - Acties: `eflux_road.start_session` en `eflux_road.stop_session` (bij één geconfigureerd laadpunt).
- **Flexibele inlogflow**:
  - Direct inloggen met E-Flux e-mailadres en wachtwoord, wanneer E-Flux voor dat account geen aanvullende verificatie vereist.
  - Of een browser-sessie-export: de JWT én het bijbehorende apparaat-token. Dit is de aanbevolen route wanneer E-Flux extra verificatie, 2FA of Cloudflare bot-checks gebruikt.
  - Home Assistant vernieuwt dit paar automatisch als Road daarom vraagt of de JWT bijna verloopt. Beide waarden roteren samen; wachtwoord, 2FA-code en browsercookie worden niet opgeslagen.

---

## Installatie

### Via HACS / Marketplace (Aanbevolen)

1. Open Home Assistant en ga naar **HACS** (of **Marketplace** in HA 2026.11+).
2. Klik rechtsboven op het menu (drie puntjes) en kies **Aangepaste repositories** (of *Toevoegen via link*).
3. Vul de repository-URL in: `https://github.com/gielk/ha-eflux-road` en kies als type **Integratie**.
4. Zoek en download **E-Flux by Road**.
5. Herstart Home Assistant.

### Handmatige installatie

1. Kopieer de map `custom_components/eflux_road` naar de map `custom_components` in je Home Assistant configuratiemap (`/config/custom_components/`).
2. Herstart Home Assistant.

---

## Integratie configureren

1. Ga in Home Assistant naar **Instellingen** → **Apparaten en diensten** → **Integratie toevoegen**.
2. Zoek naar **E-Flux by Road**.
3. Kies je inlogmethode:
   - **Inloggen met E-Flux**: Vul je e-mailadres en wachtwoord in. Als E-Flux om browserverificatie of tweestapsverificatie vraagt, gebruik je de sessietokenoptie.
   - **Bestaande E-Flux-sessie**: Kopieer de complete sessie-export uit je browser en plak die in Home Assistant. Zie [Sessie-export kopiëren](#sessie-export-kopiëren).
4. Selecteer een gevonden laadpas en laadpunt. Als je laadpunt niet gevonden wordt, kun je de gegevens handmatig invoeren. Via **Configureren** kun je deze keuze later aanpassen.

De sessie-energiesensor toont de energie van de lopende sessie en is geen doorlopende meter voor het Energiedashboard. Niet iedere provider geeft actuele sessiewaarden door. De integratie gebruikt niet-gedocumenteerde onderdelen van het gebruikersdashboard; wijzigingen bij Road kunnen de werking beïnvloeden. Een start of stop met onzekere uitkomst blijft geblokkeerd totdat de uitkomst bevestigd kan worden.

### Sessie-export kopiëren

Deze stappen zijn bedoeld voor **Google Chrome op een computer**. Het commando werkt in de console van Chrome, niet in de adresbalk of in Home Assistant.

1. Open [het E-Flux-dashboard](https://dashboard.e-flux.io/) in Chrome en log in met het account waarmee je de laadpas gebruikt. Laat dit tabblad open.
2. Open **Console** in datzelfde E-Flux-tabblad:
   - **macOS:** druk op `⌘ Command` + `⌥ Option` + `J`.
   - **Windows of Linux:** druk op `Ctrl` + `Shift` + `J`.
   - Je kunt ook via het Chrome-menu **Meer hulpprogramma's** → **Hulpprogramma's voor ontwikkelaars** openen en daar **Console** kiezen.
3. Controleer of zowel de sessie als het apparaat-token aanwezig zijn. Typ of plak de volgende regel achter de `>` in de console en druk op Enter:

   ```javascript
   Boolean(
     (sessionStorage.getItem('e_flux_jwt') || localStorage.getItem('e_flux_jwt')) &&
     localStorage.getItem('e_flux_device_token')
   )
   ```

   Verschijnt `true`, ga dan verder. Bij `false` ontbreekt minstens één waarde: controleer of je bent ingelogd en of de console bij het E-Flux-tabblad hoort. Als opnieuw inloggen niet helpt, kan E-Flux de opslagmethode hebben gewijzigd.

4. Kopieer beide waarden als één beveiligde export naar je klembord met deze regel en druk op Enter:

   ```javascript
   copy([
     sessionStorage.getItem('e_flux_jwt') || localStorage.getItem('e_flux_jwt'),
     localStorage.getItem('e_flux_device_token')
   ].join('|'))
   ```

   `undefined` als resultaat is hierbij normaal: de export staat op je klembord en wordt niet in de console weergegeven.
5. Ga terug naar Home Assistant en kies in de E-Flux-installatieflow **Bestaande E-Flux-sessie**. Plak de volledige export in het afgeschermde veld met `⌘ Command` + `V` op Mac of `Ctrl` + `V` op Windows/Linux en ga verder. Kopieer en plak op hetzelfde apparaat; een klembord wordt niet automatisch tussen apparaten gedeeld.

**Bestaande installatie bijwerken:** ga naar **Instellingen** → **Apparaten en diensten** → **E-Flux by Road** → **Opnieuw configureren** en plak daar dezelfde volledige export. De laadpas- en laadpuntkeuze blijven behouden.

**Liever zonder commando?** Open in Chrome DevTools het tabblad **Application**. Kijk onder **Session storage** en, als het daar ontbreekt, onder **Local storage** bij de oorsprong `https://dashboard.e-flux.io`. Noteer daar de sleutels `e_flux_jwt` en `e_flux_device_token`; beide zijn nodig. De consolemethode is veiliger, omdat je dan niet handmatig een JSON-export hoeft te maken.

Behandel de volledige export als een wachtwoord: deel hem niet via chat, screenshots of GitHub. Zolang Road de gekoppelde sessie accepteert, ververst Home Assistant deze zelf. Log je uit, trekt Road het apparaat-token in, of faalt een vernieuwing, dan vraagt Home Assistant om opnieuw te configureren. Tot die tijd blokkeert de integratie een nieuwe start of stop liever dan met onzekere inloggegevens te handelen.

Een losse JWT wordt ook ondersteund wanneer Road daarin `deviceToken` heeft
opgenomen. De integratie herstelt het apparaat-token dan uit die JWT, ook bij
het laden van oudere configuraties die alleen de JWT bevatten. Dit vervangt
geen authenticatiecontrole: de API blijft de sessie valideren. Een expliciet
meegeleverd apparaat-token heeft voorrang. De volledige browserexport blijft
aanbevolen, omdat niet iedere JWT zo'n ingebouwde vernieuwingscredential bevat.

Bij **E-Flux-sessie moet opnieuw worden gekoppeld** ontbreekt de gekoppelde
vernieuwingscredential. Alleen dezelfde losse JWT opnieuw plakken lost dat
in oudere versies niet op. Gebruik in de melding **Aandacht vereist** de
knop **Opnieuw configureren** en plak een verse volledige browserexport.
Een ingetrokken of niet meer geaccepteerde sessie vereist opnieuw inloggen
in het E-Flux-dashboard; een integratie-update kan die niet geldig maken.

## Sessies, kosten en tarieven

De bestaande API-verzoeken staan centraal in `custom_components/eflux_road/api.py`.
Authenticatie, de updatefrequentie van 30 seconden en de bestaande start- en
stopbeveiligingen blijven ongewijzigd.

Aanvullende sensoren tonen, wanneer de CPO-endpoints deze gegevens teruggeven:

- Duur en backendkosten van de uniek gekoppelde huidige sessie.
- Energie, begintijd, eindtijd, duur, backendkosten en status van de laatste
  gevonden afgeronde sessie voor het gekozen laadpunt en de gekozen connector.
- Het ingestelde basisenergietarief in API-valuta/kWh, het starttarief in
  API-valuta per sessie en het uurtarief in API-valuta/h.

Alleen de vastgelegde leesverzoeken worden gebruikt: CPO-sessiehistorie,
sessiedetails en controllerzoekresultaten met `costSettings`. Het schrijvende
`cost-settings`-endpoint wordt nooit aangeroepen. Bestaande start- en stopacties
blijven apart beschikbaar en worden niet door deze uitleesfunctie aangeroepen.
De CPO-leesverzoeken gebruiken `https://api.e-flux.nl`, zoals het dashboard
in de HAR-export. Authenticatie, kaartgegevens, het kaartoverzicht en de
bestaande start- en stopverzoeken blijven `https://api.road.io` gebruiken.

Historie wordt maximaal iedere vijf minuten opgehaald, of iedere minuut
wanneer er geen gekoppelde MSP-sessie is en de CPO-historie de huidige sessie
moet identificeren. Tarieven worden iedere vijftien minuten opgehaald en
details van een gekoppelde actieve sessie iedere minuut. Een
sessiewissel kan historie eerder verversen. Zoekverzoeken gebruiken pagina's
van twintig records, met maximaal vijf pagina's per uitlezing. De laatste
sessie is het eerste passende record met een terminale status of geldige eindtijd in de door
`createdAt` aflopend gesorteerde historie, niet noodzakelijk het record met de
laatste eindtijd. Dit is geen volledige historische export.

De integratie koppelt de gekozen EVSE aan een controller via
`evseControllerId`, of via de expliciete combinatie `locationId` en `evseId`
in de controllerzoekresultaten. De gekozen connector moet ook matchen.
Het publieke kaartoverzicht gebruikt andere locatie- en EVSE-UID's dan de
CPO-endpoints: de kaart-EVSE is een connector, niet de CPO-controller. Bij
HTTP 404 zoekt de integratie via het bestaande accountcontrolleroverzicht
een unieke connector met dezelfde EVSE-ID, connectornummer en, indien
aanwezig, connectorobject-ID. De expliciete `locationId` en controller-ID
uit dat record worden vervolgens voor CPO-tarieven en historie gebruikt.
De instellingen voor bestaande start- en stopverzoeken worden niet gewijzigd.
Zonder expliciete koppeling blijft de bestaande terugval voor precies een
EVSE en een controller beschikbaar, maar nooit bij conflicterende ID's.
Een herhaald connectornummer alleen bewijst geen koppeling. Als de
kaartresponse al `evseControllerId` bevat, kan historie ook worden opgehaald
wanneer het tariefverzoek mislukt.

Backendkosten gebruiken uitsluitend `totalCost` met de teruggegeven `currency`.
Dit is een CPO-backendwaarde, niet automatisch de uiteindelijke chauffeursprijs.
Andere numerieke bedragen zoals `totalPrice`, kostencomponenten,
vergoedingen en FX-bedragen blijven afzonderlijke attributen. Het vastgelegde
historieverzoek gebruikt `currencyConvertMode: to-eur`; FX-bedragen worden niet
stilzwijgend als vervangende sessiekosten gebruikt.
Een btw-percentage bewijst niet dat een bedrag inclusief btw is: de integratie
vermeldt de btw-betekenis als niet gespecificeerd.

Het basisenergietarief is `pricePerKwh`; `surchargePerKwh` staat apart als
attribuut en wordt niet opgeteld. Bij ingeschakelde of onbekende
`enableEnergyMarketTracking` blijft het actuele energietarief onbekend.
De nieuwe HAR-export toont na een tariefwijziging EUR 0,57/kWh als basistarief,
met EUR 0 voor het start- en uurtarief. Dit zijn API-waarden, geen vaste
standaardwaarden in de integratie. Er worden geen
idle-tarief- of geldig-vanaf-sensoren gemaakt omdat die velden niet zijn
vastgelegd. Ontbrekende waarden blijven onbekend, nooit automatisch nul.

Optionele fouten maken werkende connectorgegevens niet onbeschikbaar.
Aanvullende sensoren behouden waar mogelijk hun laatste waarde en tonen
`resource_status`, `last_successful_update` en `stale`. Een nieuwe of verdwenen
actieve sessie wist eerdere huidige-sessiewaarden. HTTP 403/404 op optionele
endpoints leidt tot een uur wachttijd; bij HTTP 429 wordt `Retry-After`
gerespecteerd. HTTP 401 en niet-vernieuwbare sessies gebruiken de bestaande
herauthenticatieflow. MSP-accounts hebben mogelijk geen toegang tot deze
CPO-endpoints.

`no_active_session` betekent dat noch de remote-startresponses noch de
nieuwste passende CPO-transactie een huidige sessie identificeren.
De nieuwste passende CPO-transactie wordt alleen als huidig gebruikt bij
een expliciete status `ACTIVE`, zonder eindtijd en met een sessie-ID.
Een oudere `ACTIVE`-transactie achter een nieuwere afgeronde transactie
wordt niet als huidig gebruikt. Sessiedetails leveren vervolgens de actuele
energie, duur en kosten. `ACTIVE` is hierbij de sessiestatus, geen bewijs
van het actuele laadvermogen. `CHARGING` op de connector alleen
bewijst geen sessie-ID, energie, duur of kosten. `UNKNOWN` bij een startstatus
kan betekenen dat er geen remote-startrecord is; een sessie die met een
fysieke laadpas is gestart hoeft zo'n record niet te hebben. De nieuwe
tarief-HAR bevat geen sessiehistorie- of actieve-sessieresponses.
Met aanvullende alleen-lezen backendcontroles is bevestigd dat een
CPO-sessie actief kan zijn terwijl het MSP-overzicht leeg is.
Controleer bij onbekende waarden
eerst `resource_status` in de sensorattributen; `http_404` is een mislukte
uitlezing, niet een bevestiging dat het tarief of de sessie ontbreekt.

## API-diagnose en privacy

Debuglogging van `custom_components.eflux_road.api` toont alleen de HTTP-methode,
het bekende endpointpad zonder querywaarden of dynamische sessie-ID's, de
HTTP-status, toegestane JSON-hoofdsleutels en het aantal records als `data` een
lijst is. Onbekende paden en hoofdsleutels worden afgeschermd. Bij HTTP-fouten
wordt de responsebody niet gelezen voor logging; sleutels en aantallen zijn dan
onbekend. Wachtwoorden, tokens, headers, kaartnummers en responsewaarden worden
niet gelogd.

Downloadbare Home Assistant-diagnostiek bevat alleen update-uitkomsten,
tijdstippen en aantallen. Configuratie, account-, locatie- en controller-ID's,
kaartgegevens en ruwe responses worden niet opgenomen. De endpoints zijn
ongedocumenteerd en kunnen wijzigen; onbekende structuren worden niet geraden.

Deel voor onderzoek alleen methode, pad, geschoonde parameters, HTTP-status en
de noodzakelijke JSON-structuur. Vervang gekoppelde ID's consequent door
voorbeeldwaarden. Verwijder JWT's, apparaat-tokens, Authorization- en
Cookie-headers, wachtwoorden, volledige laadpas-/RFID-nummers en
persoonsgegevens. Deel geen onbewerkte HAR- of cURL-export. Ook bestaande
Home Assistant-statusattributen kunnen locatiegegevens bevatten.

---

## Automatisering: Automatisch starten bij inpluggen Tesla

Een automatisering moet de daadwerkelijke aansluiting en de juiste auto betrouwbaar herkennen. Tesla-sensoren en de kaartstatus van E-Flux kunnen vertraagd zijn; controleer de beschikbare lokale laadpaalstatus en de bestaande voertuigdetectie voordat je automatisch starten activeert. De kaartstatus `CHARGING` bewijst niet dat er energie wordt geleverd.

Een oud startverzoek kan bij Road op `ACTIVE` blijven staan terwijl de bijbehorende sessie is afgerond. De integratie herkent dit alleen als de sessie expliciet aan hetzelfde verzoek en gekozen laadpunt is gekoppeld en als afgerond wordt gemeld. Het aantal actieve sessies blijft een controle voor het hele account; een actieve of onduidelijke sessie blokkeert een nieuwe start. De oorspronkelijke en afgeleide status zijn apart zichtbaar.

Road weigert een nieuwe start (HTTP 412) zolang zo'n oud verzoek op `ACTIVE` staat. Dit komt vooral voor na een sessie zonder geladen energie. De integratie sluit het afgeronde verzoek daarom eerst af met een stopverzoek en start daarna. Road beantwoordt dat stopverzoek met een fout, maar zet het verzoek wel op `ERROR`; zonder lopende sessie telt die status als afgerond.
