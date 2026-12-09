FROM node:22-alpine AS build
WORKDIR /app
COPY package*.json .
RUN npm ci
COPY index.html .
COPY src src
RUN npm run build

FROM alpine:3
COPY --from=build /app/dist /dist
CMD ["sh", "-ec", "cp -R /dist/. /output/"]
