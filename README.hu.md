# Synology DS720+ USB VBUS – kísérleti vizsgálat

A DS720+ két külső USB-csatlakozójának 5 V-os tápellátása a szokásos USB-hub vezérlés helyett külön GPIO-khoz kapcsolódik. A vizsgált példány DSM 7.2.2, kernel 4.4.302+.

- Előlapi USB: GPIO29, aktív magas szint.
- Hátlapi USB: GPIO30, aktív magas szint.
- Két külön lámpapróba igazolta a fizikai tápellátás megszakítását és visszaállását (kb. 15, illetve 30 másodperc). A másik port GPIO-szintje magas maradt.
- A szokásos uhubctl-féle USB-hub portkapcsolás nem támogatott a leírt gyökérhubokon.

A nyilvános segédprogram alapértelmezésben csak állapotot olvas, és csak kifejezett jóváhagyással, 1–30 másodperces, lámpás próbaimpulzust végez. Modell-, kernel-, eszközfa-, gyökérhub- és eszközellenőrzéssel, külön visszakapcsolási felügyelettel rendelkezik.

**Fontos:** nem biztonságos tároló- vagy UPS-vezérlő, nem állandó kikapcsoló, és nem automatikus mentési megoldás. A próba előtt minden külső USB-eszközt le kell választani; csak egyszerű, USB-eszközként nem megjelenő lámpa maradhat. Meghibásodás esetén a visszakapcsolást szoftver nem tudja minden helyzetben garantálni.

Az alapul szolgáló módszer és a lámpás megfigyelés valós hardveren igazolt; a közzétételre készült, szigorúbb segédprogramot külön offline tesztekkel ellenőriztük, nem futtattuk újra a NAS-on. A részletes angol dokumentáció az alkalmazás feltételeit és az eredeti gyártói forrásokat is tartalmazza.
