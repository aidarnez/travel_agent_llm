# Карта Remanso

Векторные слои центров Казани, Калуги, Москвы и Санкт-Петербурга собраны из [OpenFreeMap](https://openfreemap.org/), © [OpenMapTiles](https://openmaptiles.org/), данные © [участники OpenStreetMap](https://www.openstreetmap.org/copyright). Производная база геоданных распространяется на условиях [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/).

Источник — https://tiles.openfreemap.org/planet/20261214_190122_pt/{z}/{x}/{y}.pbf . Скрипт scripts/build_city_maps.py описывает область покрытия, фильтры, преобразование в Web Mercator и генерацию файлов. Каждый .bin — JSON в gzip, слои — контуры SVG с точностью 4096 единиц на тайл масштаба 12. Порядок слоёв указан в remanso-atlas.js. Рендеринг через Leaflet 1.9.4 (лицензия BSD-2-Clause, web/vendor/leaflet/LICENSE).
